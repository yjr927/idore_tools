"""The studio's persistent casting choice for newly submitted videos."""
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

SITE = Path(__file__).resolve().parents[1] / 'site'
DEFAULT = {'schema_version': 1, 'default_character_group': 'Matthew',
           'allowed_character_groups': ['Matthew'], 'applies_to': 'new_video_generations',
           'duo_character_groups': ['Matthew', 'Lumen'], 'duo_generation_status': 'waiting_motion_support',
           'allow_existing_remote_recovery': True}


def load_generation_policy(site=None):
    path = (Path(site) if site is not None else SITE) / 'data/generation-policy.json'
    try:
        # A missing policy must never restore unrestricted casting.
        raw = path.read_text() if path.exists() else json.dumps(DEFAULT)
        if len(raw) > 16000:
            raise ValueError()
        policy = json.loads(raw)
        names = policy.get('allowed_character_groups')
        duo = policy.get('duo_character_groups')
        if (policy.get('schema_version') != 1 or policy.get('applies_to') != 'new_video_generations'
                or not isinstance(names, list) or not 1 <= len(names) <= 20
                or any(not isinstance(n, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9 _-]{0,79}', n) for n in names)
                or policy.get('default_character_group') not in names
                or not isinstance(duo, list) or len(duo) != 2 or len(set(duo)) != 2
                or any(not isinstance(n, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9 _-]{0,79}', n) for n in duo)
                or policy.get('duo_generation_status') not in ('waiting_motion_support', 'enabled')
                or type(policy.get('allow_existing_remote_recovery')) is not bool):
            raise ValueError()
        return policy
    except (OSError, ValueError, TypeError, AttributeError):
        from scripts.pipeline_state import PipelineError
        raise PipelineError('invalid_generation_policy', '角色生成规则无法核对，已停止新的视频提交。') from None


def character_identity(character):
    if not isinstance(character, dict):
        return ''
    value = character.get('character_group') or character.get('name')
    return value.strip() if isinstance(value, str) else ''


def character_allowed(character, policy=None):
    policy = load_generation_policy() if policy is None else policy
    return character_identity(character).casefold() in {n.casefold() for n in policy['allowed_character_groups']}


def require_duo_characters(cast, site=None):
    """Authorize the two distinct, original identity images in motion-track order."""
    from scripts.pipeline_state import PipelineError
    from scripts.run_agent_motion import source_file
    policy = load_generation_policy(site)
    site = Path(site) if site is not None else SITE
    if (policy['duo_generation_status'] != 'enabled' or policy['duo_character_groups'] != ['Matthew', 'Lumen']
            or not isinstance(cast, (list, tuple)) or len(cast) != 2
            or [character_identity(c) for c in cast] != ['Matthew', 'Lumen']
            or len({c.get('id') for c in cast}) != 2 or len({c.get('sha256') for c in cast}) != 2
            or any(c.get('enabled') is not True or c.get('auto_match_eligible') is not True
                   or c.get('canonical_for_role') is not True or c.get('auto_match_blockers')
                   or c.get('cast_type') != 'solo' or c.get('asset_kind') not in ('portrait', 'single_character')
                   or not source_file(site, c) for c in cast)):
        raise PipelineError('duo_material_required', '双人生成需要 Matthew 和 Lumen 两张已启用并核验的独立角色原图。')
    return policy


def duo_cast(catalog, site=None):
    from scripts.pipeline_state import PipelineError
    result = []
    for name in ('Matthew', 'Lumen'):
        matches = [c for c in catalog if isinstance(c, dict) and character_identity(c) == name
                   and c.get('enabled') is True and c.get('canonical_for_role') is True
                   and c.get('auto_match_eligible') is True and not c.get('auto_match_blockers')]
        if len(matches) != 1:
            raise PipelineError('duo_material_required', '请为 Matthew 和 Lumen 各保留一张已启用的主角色原图。')
        result.append(matches[0])
    require_duo_characters(result, site)
    return result


def require_generation_character(character, item=None, site=None):
    policy = load_generation_policy(site)
    remote = (item or {}).get('remote_id')
    if isinstance(remote, str) and remote.strip() and policy['allow_existing_remote_recovery']:
        return policy  # Callers must recover this ID, never submit a replacement.
    if not character_allowed(character, policy):
        from scripts.pipeline_state import PipelineError
        raise PipelineError('character_policy_mismatch', '今后新视频仅使用 ' + policy['default_character_group'] + '；此任务没有提交生成。')
    return policy


def manual_generation_character(settings, site=None):
    """A generic cloud request must still use a current approved identity image."""
    from scripts.pipeline_state import PipelineError
    from scripts.run_agent_motion import source_file
    site = Path(site) if site is not None else SITE
    policy = load_generation_policy(site)
    try:
        catalog = json.loads((site / 'data/characters.json').read_text())['items']
    except (OSError, ValueError, TypeError, KeyError):
        raise PipelineError('material_required', '暂时无法核对当前角色素材，没有提交生成。') from None
    allowed = [c for c in catalog if isinstance(c, dict) and character_allowed(c, policy)
               and c.get('enabled') is True and c.get('auto_match_eligible') is True
               and not c.get('auto_match_blockers') and c.get('asset_kind') in ('portrait', 'single_character')
               and c.get('cast_type') == 'solo' and source_file(site, c)]
    selected = next((c for c in allowed if c['image_url'] == settings.get('first_frame_url')), None)
    last = settings.get('last_frame_url')
    if (settings.get('mode') not in ('frames', 'references') or selected is None
            or last and not any(c['image_url'] == last and character_identity(c) == character_identity(selected) for c in allowed)):
        raise PipelineError('character_policy_mismatch', '新视频仅使用 ' + policy['default_character_group'] + ' 的已启用原图；请在首帧或角色参考模式选择这张素材。')
    return selected


def pinned_photo_path(value):
    """Return a safe repository-relative immutable original image path."""
    try:
        if not isinstance(value, str) or len(value) > 2400:
            return None
        uri = urlsplit(value)
        if uri.scheme != 'https' or uri.netloc != 'raw.githubusercontent.com' or uri.query or uri.fragment:
            return None
        path = unquote(uri.path)
        if re.search(r'[?#\\%\x00-\x1f\x7f]', path):
            return None
        match = re.fullmatch(r'/yjr927/idore_tools/[0-9a-f]{40}/((?:site/characters|material-archive)/.+\.(?:png|jpg|jpeg|webp))', path, re.I)
        if not match or any(part in ('', '.', '..') for part in path[1:].split('/')):
            return None
        return match[1]
    except (TypeError, ValueError):
        return None

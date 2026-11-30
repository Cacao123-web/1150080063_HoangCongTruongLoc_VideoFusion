import math
import re


MAX_TARGET_SECONDS = 600


def clock(seconds):
    if seconds is None:
        return '—'
    minutes, remainder = divmod(round(seconds, 6), 60)
    return f'{int(minutes):02d}:{remainder:09.6f}'.rstrip('0').rstrip('.')


def parse_target(minutes, seconds):
    if not re.fullmatch(r'[0-9]+', minutes or '') or not re.fullmatch(r'[0-9]+', seconds or ''):
        raise ValueError('invalid_target')
    minutes = minutes.lstrip('0') or '0'
    seconds = seconds.lstrip('0') or '0'
    if len(minutes) > len(str(MAX_TARGET_SECONDS // 60)) or len(seconds) > 2:
        raise ValueError('invalid_target')
    if int(seconds) > 59:
        raise ValueError('invalid_target')
    return validate_target(int(minutes) * 60 + int(seconds))


def validate_target(target, source=None):
    """Normalize stored whole seconds while preserving fractional targets from older jobs."""
    if not math.isfinite(target) or not 0 < target <= MAX_TARGET_SECONDS:
        raise ValueError('invalid_target')
    if source is not None and target >= source:
        raise ValueError('target_exceeds_source')
    return int(target) if target == int(target) else target


def matches_target(actual, target):
    return target * 0.9 <= actual <= target * 1.1


def matches_story_duration(actual, target, report):
    if matches_target(actual, target):
        return True
    completion = report.get('completion')
    adjustment = report.get('duration_adjustment') or {}
    return ((completion == 'shorter' and 0 < actual < target)
            or (completion == 'longer' and actual > target
                and report.get('ai', {}).get('provider') == 'gemini'
                and report.get('approved_story') == report.get('draft_story')
                and adjustment.get('target_seconds') == target
                and abs(actual - adjustment.get('selected_piper_seconds', 0)) <= .12))

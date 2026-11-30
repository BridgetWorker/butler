"""Validated profile settings; activity and pause restrict opted-in capture."""
import json
import os
import re
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LEGACY_BASE_KEYS = frozenset({
    'timezone', 'tone', 'persistence', 'dailyLimit',
    'quietEnabled', 'quietStart', 'quietEnd',
    'activityEnabled', 'notificationsEnabled',
})

_BOOL_KEYS = (
    'quietEnabled', 'activityEnabled', 'notificationsEnabled', 'paused',
    'lifetimeAwarenessEnabled', 'applySystemControls',
    'suppressWarningNotifications', 'interimAssistantMessages',
    'busyAckNotifications', 'longRunningNotifications',
    'skillNudgesEnabled', 'gatewayRestartNotifications',
    'gatewayMessageTimestamps', 'naturalStatusStyle',
    'phoneEnabled', 'ownerRingEnabled', 'quietHoursBreakthrough',
    'inboundScreeningEnabled', 'smsEnabled', 'callEscalationEnabled',
)

WAKE_DELIVERY_MODES = ('external', 'inject')
CALL_KIND_CHOICES = ('commitment', 'non_negotiable', 'check_in', 'watch', 'open_loop')
# key -> (low, high) for the escalation integer settings.
_ESCALATION_INT_RANGES = {
    'smsAfterMinutes': (5, 240),
    'maxSmsPerDay': (0, 20),
    'callAfterMinutes': (5, 240),
    'maxCallsPerDay': (0, 10),
}

# Duet (brief, check-in sweeps, preferences). List keys hold senders (email or domain) or free-text topics.
DUET_SENDER_KEYS = ('vipSenders', 'ignoreSenders')
DUET_LIST_KEYS = DUET_SENDER_KEYS + ('topics',)
DUET_LIST_MAX_ENTRIES = 100
DUET_LIST_MAX_CHARS = 200
# key -> (low, high) for the Duet integer settings.
DUET_INT_RANGES = {
    'sweepIntervalMinutes': (60, 480),
    'sweepDailyLimit': (0, 24),
    'followupAfterDays': (1, 14),
    'followupMaxAgeDays': (2, 60),
}
DUET_TIME_KEYS = ('briefTime', 'briefCatchupUntil', 'sweepWindowStart', 'sweepWindowEnd')
DUET_BOOL_KEYS = ('briefEnabled', 'sweepEnabled')
# Owner-only Duet keys: never in the model allowlist (see awareness._MODEL_MUTABLE_KEYS).
DUET_OWNER_ONLY = frozenset({'calendars', 'weatherEntity', 'briefCatchupUntil', 'sweepDailyLimit',
                             'followupMaxAgeDays'})
# Every Duet preference key (the dashboard "defaults" preset keeps these).
DUET_KEYS = frozenset(DUET_LIST_KEYS) | DUET_OWNER_ONLY | frozenset(DUET_BOOL_KEYS) | frozenset(DUET_TIME_KEYS) | frozenset(DUET_INT_RANGES)

_HHMM_RE = re.compile(r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')
_EMAIL_RE = re.compile(r'^[a-z0-9._%+\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)+$')
_DOMAIN_RE = re.compile(r'^[a-z0-9\-]+(?:\.[a-z0-9\-]+)+$')
_CALENDAR_RE = re.compile(r'^calendar\.[a-z0-9_]+$')
_WEATHER_RE = re.compile(r'^weather\.[a-z0-9_]+$')
_E164_RE = re.compile(r'^\+[1-9]\d{6,14}$')
_AGENT_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


def defaults():
    return dict(
        displayName='',
        addressAs='',
        timezone='',
        tone='Balanced',
        persistence='Occasional',
        dailyLimit=8,
        maxUnanswered=3,
        minWakeGapMinutes=30,
        quietEnabled=False,
        quietStart='',
        quietEnd='',
        activityEnabled=False,
        notificationsEnabled=False,
        paused=False,
        lifetimeAwarenessEnabled=True,
        applySystemControls=False,
        suppressWarningNotifications=True,
        toolProgressMode='off',
        interimAssistantMessages=False,
        busyAckNotifications=False,
        longRunningNotifications=False,
        backgroundProcessNotifications='error',
        memoryNotifications='off',
        skillNudgesEnabled=False,
        gatewayRestartNotifications=False,
        gatewayMessageTimestamps=True,
        naturalStatusStyle=True,
        phoneEnabled=False,
        ownerRingEnabled=False,
        ownerPhone='',
        quietHoursBreakthrough=False,
        maxRingsPerHour=3,
        minRingGapSeconds=120,
        inboundScreeningEnabled=False,
        livekitAgentName='butler-voice',
        callerName='Butler',
        wakeDelivery='external',
        smsEnabled=True,
        smsAfterMinutes=15,
        maxSmsPerDay=4,
        callEscalationEnabled=True,
        callAfterMinutes=15,
        callKinds=['non_negotiable'],
        maxCallsPerDay=3,
        vipSenders=[],
        ignoreSenders=[],
        topics=[],
        calendars=[],
        weatherEntity='',
        briefEnabled=False,
        briefTime='06:30',
        briefCatchupUntil='11:00',
        sweepEnabled=False,
        sweepIntervalMinutes=120,
        sweepWindowStart='07:00',
        sweepWindowEnd='23:00',
        sweepDailyLimit=6,
        followupAfterDays=3,
        followupMaxAgeDays=14,
    )


def quiet_human_preset(current=None):
    """Recommended low-noise human texting posture for system load controls."""
    base = dict(defaults() if current is None else current)
    base.update(
        lifetimeAwarenessEnabled=True,
        applySystemControls=True,
        suppressWarningNotifications=True,
        toolProgressMode='off',
        interimAssistantMessages=False,
        busyAckNotifications=False,
        longRunningNotifications=False,
        backgroundProcessNotifications='error',
        memoryNotifications='off',
        skillNudgesEnabled=False,
        gatewayRestartNotifications=False,
        gatewayMessageTimestamps=True,
        naturalStatusStyle=True,
    )
    return base


def normalize_list_entry(key, value):
    """Normalize one Duet list entry (raises ValueError). Senders become lowercase email or bare domain."""
    if not isinstance(value, str):
        raise ValueError(f'{key} entries must be strings')
    text = value.strip()
    if not text or len(text) > DUET_LIST_MAX_CHARS or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError(f'Invalid {key} entry')
    if key in DUET_SENDER_KEYS:
        text = text.lower()
        for prefix in ('*.', '@'):
            if text.startswith(prefix):
                text = text[len(prefix):]
        if not (_EMAIL_RE.fullmatch(text) or _DOMAIN_RE.fullmatch(text)):
            raise ValueError(f'{key} entries must be an email address or a domain')
    return text


def normalize_list(key, values):
    """Validate and normalize a Duet list: de-duplicated (order kept), at most 100 entries."""
    if not isinstance(values, list):
        raise ValueError(f'{key} must be a list of strings')
    out = []
    for value in values:
        entry = normalize_list_entry(key, value)
        if entry not in out:
            out.append(entry)
    if len(out) > DUET_LIST_MAX_ENTRIES:
        raise ValueError(f'{key} may hold at most {DUET_LIST_MAX_ENTRIES} entries')
    return out


def validate(data):
    base = defaults()
    # Preserve existing profile files saved before newer settings keys existed,
    # while still rejecting unknown keys or incomplete arbitrary dicts.
    if isinstance(data, dict) and _LEGACY_BASE_KEYS.issubset(data) and set(data).issubset(base):
        merged = dict(base)
        merged.update(data)
        data = merged
    if not isinstance(data, dict) or set(data) != set(base):
        raise ValueError('Expected exactly the supported settings')
    display_name = data['displayName']
    if not isinstance(display_name, str) or len(display_name) > 80 or any(ord(c) < 32 for c in display_name):
        raise ValueError('Invalid displayName')
    address_as = data['addressAs']
    if not isinstance(address_as, str) or len(address_as) > 40 or any(ord(c) < 32 for c in address_as):
        raise ValueError('Invalid addressAs')
    if not isinstance(data['timezone'], str) or len(data['timezone']) > 128:
        raise ValueError('Invalid timezone')
    if data['timezone']:
        if data['timezone'].startswith('/') or '..' in data['timezone']:
            raise ValueError('Invalid IANA timezone')
        try:
            ZoneInfo(data['timezone'])
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Invalid IANA timezone') from None
    if data['tone'] not in ('Gentle', 'Supportive', 'Balanced', 'Direct', 'Strict'):
        raise ValueError('Invalid tone')
    if data['persistence'] not in ('Minimal', 'Occasional', 'Regular', 'Persistent'):
        raise ValueError('Invalid persistence')
    limit = data['dailyLimit']
    if limit is not None and (type(limit) is not int or not 0 <= limit <= 1000):
        raise ValueError('Daily limit must be 0–1000 or unset')
    for key, hi in (('maxUnanswered', 100), ('minWakeGapMinutes', 1440)):
        if type(data[key]) is not int or not 0 <= data[key] <= hi:
            raise ValueError(f'{key} must be an integer 0-{hi}')
    for key in _BOOL_KEYS:
        if type(data[key]) is not bool:
            raise ValueError(f'{key} must be boolean')
    if data['toolProgressMode'] not in ('off', 'new', 'all'):
        raise ValueError('Invalid toolProgressMode')
    if data['backgroundProcessNotifications'] not in ('off', 'error', 'concise', 'result', 'all'):
        raise ValueError('Invalid backgroundProcessNotifications')
    if data['memoryNotifications'] not in ('off', 'on', 'verbose'):
        raise ValueError('Invalid memoryNotifications')
    for key in ('quietStart', 'quietEnd'):
        if not isinstance(data[key], str) or (data[key] and not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', data[key])):
            raise ValueError(f'Invalid {key}')
    if data['quietEnabled'] and (not data['quietStart'] or not data['quietEnd'] or data['quietStart'] == data['quietEnd']):
        raise ValueError('Quiet hours require distinct start and end times')
    if not isinstance(data['ownerPhone'], str) or len(data['ownerPhone']) > 20:
        raise ValueError('Invalid ownerPhone')
    if data['ownerPhone'] and not _E164_RE.fullmatch(data['ownerPhone']):
        raise ValueError('ownerPhone must be E.164 (e.g. +14155551234) or empty')
    if type(data['maxRingsPerHour']) is not int or not 1 <= data['maxRingsPerHour'] <= 20:
        raise ValueError('maxRingsPerHour must be an integer 1-20')
    if type(data['minRingGapSeconds']) is not int or not 30 <= data['minRingGapSeconds'] <= 86400:
        raise ValueError('minRingGapSeconds must be an integer 30-86400')
    if data['wakeDelivery'] not in WAKE_DELIVERY_MODES:
        raise ValueError('wakeDelivery must be external or inject')
    for key, (lo, hi) in _ESCALATION_INT_RANGES.items():
        if type(data[key]) is not int or not lo <= data[key] <= hi:
            raise ValueError(f'{key} must be an integer {lo}-{hi}')
    kinds = data['callKinds']
    if (not isinstance(kinds, list) or len(set(kinds)) != len(kinds)
            or any(k not in CALL_KIND_CHOICES for k in kinds)):
        raise ValueError('callKinds must be a list of unique item kinds')
    if not isinstance(data['livekitAgentName'], str) or not _AGENT_NAME_RE.fullmatch(data['livekitAgentName']):
        raise ValueError('Invalid livekitAgentName')
    if (not isinstance(data['callerName'], str) or not 1 <= len(data['callerName'].strip()) <= 64
            or any(ord(ch) < 32 for ch in data['callerName'])):
        raise ValueError('Invalid callerName')
    cleaned = dict(data)
    for key in DUET_LIST_KEYS:
        cleaned[key] = normalize_list(key, data[key])
    calendars = data['calendars']
    if (not isinstance(calendars, list) or len(calendars) > 30 or len(set(calendars)) != len(calendars)
            or any(not isinstance(c, str) or not _CALENDAR_RE.fullmatch(c) for c in calendars)):
        raise ValueError('calendars must be a list of up to 30 unique calendar entity ids')
    cleaned['calendars'] = list(calendars)
    weather = data['weatherEntity']
    if not isinstance(weather, str) or (weather and not _WEATHER_RE.fullmatch(weather)):
        raise ValueError('weatherEntity must be empty or a weather entity id')
    for key in DUET_BOOL_KEYS:
        if type(data[key]) is not bool:
            raise ValueError(f'{key} must be boolean')
    for key in DUET_TIME_KEYS:
        if not isinstance(data[key], str) or not _HHMM_RE.fullmatch(data[key]):
            raise ValueError(f'{key} must be HH:MM')
    if data['briefCatchupUntil'] <= data['briefTime']:
        raise ValueError('briefCatchupUntil must be later than briefTime')
    if data['sweepWindowStart'] >= data['sweepWindowEnd']:
        raise ValueError('sweepWindowStart must be before sweepWindowEnd')
    for key, (lo, hi) in DUET_INT_RANGES.items():
        if type(data[key]) is not int or not lo <= data[key] <= hi:
            raise ValueError(f'{key} must be an integer {lo}-{hi}')
    if data['followupMaxAgeDays'] <= data['followupAfterDays']:
        raise ValueError('followupMaxAgeDays must exceed followupAfterDays')
    cleaned['displayName'] = display_name.strip()
    cleaned['addressAs'] = address_as.strip()
    cleaned['callKinds'] = list(kinds)
    return cleaned


def load(directory):
    try:
        with (Path(directory) / 'settings.json').open(encoding='utf-8') as file:
            return validate(json.load(file))
    except FileNotFoundError:
        return defaults()


def save(directory, data):
    data = validate(data)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, path = tempfile.mkstemp(prefix='.settings-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump(data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(path, directory / 'settings.json')
    finally:
        if os.path.exists(path):
            os.unlink(path)
    return data

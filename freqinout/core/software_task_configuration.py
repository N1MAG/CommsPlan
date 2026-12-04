"""Explicit application task ownership; presentation and saves share this contract."""
from copy import deepcopy

_TASK_SCOPE_FIELDS: dict[str, tuple[str, ...]] = {
    "flrig_control": (
        "settings_identity_mode", "host", "port", "flrig_application_path",
        "flrig_configuration_path", "flrig_launch_control", "flrig_launch_at_startup",
    ),
    "fldigi_modem_logs": (
        "settings_identity_mode", "fldigi_host", "secondary_port", "storage_path",
        "secondary_storage_path", "fldigi_application_path", "fldigi_configuration_path",
        "fldigi_launch_control", "fldigi_launch_at_startup",
    ),
    "flmsg": (
        "settings_identity_mode", "flmsg_application_path", "flmsg_message_path",
        "flmsg_configuration_path", "flmsg_launch_control", "flmsg_launch_at_startup",
    ),
    "flamp_signing": (
        "settings_identity_mode", "flamp_application_path", "flamp_receive_path",
        "flamp_configuration_path", "flamp_launch_control", "flamp_launch_at_startup",
    ),
}
_TASK_SCOPE_COMPONENTS = {
    "flrig_control": ("flrig",),
    "fldigi_modem_logs": ("fldigi",),
    "flmsg": ("flmsg",),
    "flamp_signing": ("flamp",),
    "message_folders": (),
}

_FAMILY_TASK_FIELDS = {
    'js8call': {
        'application_profile': ('application_path', 'settings_identity_mode', 'rig_name',
            'launch_command', 'process_application_path', 'configuration_path', 'instance_name',
            'launch_control', 'custom_argv'),
        'api_radio': ('host', 'port', 'offset_hz'),
        'message_storage': ('storage_path', 'directed_path', 'all_path', 'inbox_path', 'configuration_path'),
        'ingest_forms': ('storage_path', 'directed_path', 'all_path', 'inbox_path'),
        'launch': ('application_path', 'settings_identity_mode', 'rig_name', 'launch_control',
            'launch_at_startup', 'launch_command', 'process_application_path', 'custom_argv', 'working_directory'),
    },
    'varac': {
        'application_radio': ('application_path', 'configuration_path', 'instance_name', 'launch_control'),
        'runtime_paths': ('storage_path', 'secondary_storage_path', 'vara_runtime_path', 'vara_ini_path',
            'bbs_archive_path', 'settings_root', 'outbox_path', 'bbs_path'),
        'launch': ('application_path', 'configuration_path', 'launch_control', 'launch_at_startup',
            'launch_command', 'process_application_path', 'wine_runner', 'wine_prefix',
            'custom_argv', 'working_directory'),
    },
    'fast_light': {
        'message_folders': ('flmsg_message_path', 'flamp_receive_path', 'storage_path', 'secondary_storage_path'),
    },
}


# Launch exposes component selection plus launch/profile fields, not API/log edits.
_FAMILY_TASK_FIELDS['fast_light']['launch'] = tuple(
    f'{part}_{suffix}' for part in ('flrig','fldigi','flmsg','flamp')
    for suffix in ('enabled','application_path','configuration_path','launch_control','launch_at_startup')
) + ('settings_identity_mode',)


def application_task_fields(family, task):
    if task in ('', 'overview', 'advanced', None):
        return None  # explicit complete-application review
    fields = _FAMILY_TASK_FIELDS.get(family, {}).get(task)
    if family == 'fast_light' and fields is None:
        fields = _TASK_SCOPE_FIELDS.get(task)
    if fields is None:
        raise ValueError('This task has no application configuration Save.')
    fields = set(fields)
    if family == 'fast_light' and task in _TASK_SCOPE_COMPONENTS:
        fields.update(part+'_enabled' for part in _TASK_SCOPE_COMPONENTS[task])
    if family == 'fast_light':
        for part, alias in (('flrig','application_path'),('fldigi','secondary_application_path')):
            if part+'_application_path' in fields:
                fields.add(alias)
    if family == 'js8call' and task in ('message_storage','ingest_forms'):
        fields.update(('received_files_enabled','received_files_path','received_files_existing','profile_paths_acknowledged'))
    return frozenset(fields)


def task_candidate(family, task, base, values):
    fields = application_task_fields(family, task)
    if fields is None:
        return deepcopy(dict(values))
    result = deepcopy(dict(base))
    for key in fields:
        if key in values:
            result[key] = deepcopy(values[key])
    # Review marks affect normalization; only selected fields have been reviewed.
    result['__edited_fields__'] = sorted(set(values.get('__edited_fields__', ())) & fields)
    return result

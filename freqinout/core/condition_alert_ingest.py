from __future__ import annotations

from typing import Any, Mapping, Sequence
from dataclasses import replace

from freqinout.core.condition_alerts import (
    ConditionAlertMatch,
    ConditionAlertRule,
    condition_alert_message_from_intelligence,
    condition_alert_rules_from_settings,
    match_condition_alert_rules,
)
from freqinout.core.message_intelligence import MessageIntelligence
from freqinout.core.observation_projection import Observation, observation_from_condition_alert_match


def condition_alert_matches_for_message_intelligence(
    info: MessageIntelligence,
    rules_or_settings: Sequence[ConditionAlertRule | Mapping[str, Any]] | Mapping[str, Any] | str | None,
    *,
    source_ref: str,
    source_family: str = "",
    source_radio_id: int | None = None,
    source_app: str = "",
    received_utc: str = "",
    auth_state: str = "",
    trusted_state: str = "",
    operator_context: Mapping[str, Any] | None = None,
    conn=None,
) -> tuple[ConditionAlertMatch, ...]:
    rules = _rules_from_any(rules_or_settings)
    if not rules:
        return ()
    from freqinout.core.message_intelligence_items import prepare_intelligence_items, automation_eligible
    from freqinout.core.message_traffic_policy import source_context_from_metadata
    prepared = prepare_intelligence_items(source_ref, info.metadata.get('intelligence_source_text',info.body), subject=info.subject,
        source_context=source_context_from_metadata(info.metadata),
        body_complete=info.metadata.get('body_complete',True) is not False)
    matches = []
    for item in prepared.items:
        context=item.context
        if conn is not None:
            from freqinout.core.intelligence_receipt_context import resolve_item_context
            from freqinout.core.message_intelligence_items import TrafficContext
            resolved=resolve_item_context(conn,source_ref,item)
            if resolved is not None:
                context=TrafficContext(**resolved['context'])
        if not item.body_complete or not automation_eligible(context):
            continue
        child = info if not prepared.is_bulletin else replace(
            info, body=item.text, subject='', summary=item.text,
            topics=item.topics, topic_evidence=item.topic_evidence,
            state=item.state, grid=item.grid)
        message = condition_alert_message_from_intelligence(
            child,
            source_ref=source_ref + ('#item:' + item.item_id if prepared.is_bulletin else ''),
            source_family=source_family, source_radio_id=source_radio_id,
            source_app=source_app, received_utc=received_utc,
            auth_state=auth_state, trusted_state=trusted_state,
            operator_context=operator_context)
        message=replace(message,effective_context=context)
        matches.extend(match_condition_alert_rules(rules, message))
    return tuple(matches)



def condition_alert_observations_for_message_intelligence(
    info: MessageIntelligence,
    rules_or_settings: Sequence[ConditionAlertRule | Mapping[str, Any]] | Mapping[str, Any] | str | None,
    *,
    source_ref: str,
    source_family: str = "",
    source_radio_id: int | None = None,
    source_app: str = "",
    received_utc: str = "",
    auth_state: str = "",
    trusted_state: str = "",
    operator_context: Mapping[str, Any] | None = None,
    conn=None,
) -> tuple[Observation, ...]:
    if conn is not None:
        from freqinout.core.observation_store import retire_condition_alert_observations_conn
        retire_condition_alert_observations_conn(conn,source_ref)
    matches = condition_alert_matches_for_message_intelligence(
        info,
        rules_or_settings,
        source_ref=source_ref,
        source_family=source_family,
        source_radio_id=source_radio_id,
        source_app=source_app,
        received_utc=received_utc,
        auth_state=auth_state,
        trusted_state=trusted_state,
        operator_context=operator_context, conn=conn,
    )
    return tuple(observation_from_condition_alert_match(match) for match in matches)


def _rules_from_any(
    rules_or_settings: Sequence[ConditionAlertRule | Mapping[str, Any]] | Mapping[str, Any] | str | None,
) -> tuple[ConditionAlertRule, ...]:
    if not rules_or_settings:
        return ()
    if isinstance(rules_or_settings, str):
        return condition_alert_rules_from_settings(rules_or_settings)
    if isinstance(rules_or_settings, Mapping):
        return condition_alert_rules_from_settings(rules_or_settings)
    rules: list[ConditionAlertRule] = []
    for rule in rules_or_settings:
        if isinstance(rule, ConditionAlertRule):
            rules.append(rule)
        elif isinstance(rule, Mapping):
            rules.extend(condition_alert_rules_from_settings(rule, include_builtin=False))
    return tuple(rules)

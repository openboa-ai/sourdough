"""Authoritative Board governance: RBAC access, idempotent commands, CEO messaging, decisions, and restrictions."""

from __future__ import annotations

from .access import (
    AuthorizeBoard,
    CEO_CHAT_COMMAND,
    SEND_CEO_MESSAGE,
    DECISION_COMMAND,
    SUBMIT_DECISION_ANSWER,
    RESTRICTION_COMMAND,
    PAUSE_COMPANY,
    RESUME_COMPANY,
    WORK_COMMAND,
    INTERRUPT_RUN,
    CANCEL_WORK,
    CHECKPOINT_COMMAND,
    CUT_CHECKPOINT,
    RBAC_COMMAND,
    REGISTER_OWNER,
    BIND_BOARD_PRINCIPAL,
    BOARD_VIEWER_ROLE,
    BOARD_CONTROL_ROLE,
    VALID_APPLICATION_STATUSES,
    VALID_DELIVERY_STATUSES,
    ALLOWED_AVATAR_VARIANTS,
    BoardControlRefused,
    BoardControlForbidden,
    BoardControlConflict,
    BoardAccess,
    BoardCommandOutcome,
    require_text,
    resolve_board_access,
    make_board_authorizer,
    bind_board_principal,
    upsert_agent_profile,
)

from .commands import (
    run_board_command,
    register_owner_command,
    read_scoped_command_receipt,
    read_local_command_receipt_status,
)

from .messaging import (
    post_ceo_message,
    record_ceo_reply,
    mark_ceo_message_delivered,
)

from .decisions import (
    record_decision_application_result,
    record_decision_question,
    submit_decision_answer,
)

from .restrictions import (
    apply_company_restriction,
    record_system_restriction,
    clear_company_restriction,
    execute_work_control_command,
    execute_cut_checkpoint_command,
)


__all__ = [
    "ALLOWED_AVATAR_VARIANTS",
    "AuthorizeBoard",
    "BIND_BOARD_PRINCIPAL",
    "BOARD_CONTROL_ROLE",
    "BOARD_VIEWER_ROLE",
    "BoardAccess",
    "BoardCommandOutcome",
    "BoardControlConflict",
    "BoardControlForbidden",
    "BoardControlRefused",
    "CANCEL_WORK",
    "CEO_CHAT_COMMAND",
    "CHECKPOINT_COMMAND",
    "CUT_CHECKPOINT",
    "DECISION_COMMAND",
    "INTERRUPT_RUN",
    "PAUSE_COMPANY",
    "RBAC_COMMAND",
    "REGISTER_OWNER",
    "RESTRICTION_COMMAND",
    "RESUME_COMPANY",
    "SEND_CEO_MESSAGE",
    "SUBMIT_DECISION_ANSWER",
    "VALID_APPLICATION_STATUSES",
    "VALID_DELIVERY_STATUSES",
    "WORK_COMMAND",
    "apply_company_restriction",
    "bind_board_principal",
    "clear_company_restriction",
    "execute_cut_checkpoint_command",
    "execute_work_control_command",
    "make_board_authorizer",
    "mark_ceo_message_delivered",
    "post_ceo_message",
    "read_local_command_receipt_status",
    "read_scoped_command_receipt",
    "record_ceo_reply",
    "record_decision_application_result",
    "record_decision_question",
    "record_system_restriction",
    "register_owner_command",
    "require_text",
    "resolve_board_access",
    "run_board_command",
    "submit_decision_answer",
    "upsert_agent_profile",
]

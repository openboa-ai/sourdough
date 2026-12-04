"""Domain-neutral Company Collaboration Layer (Messenger + Shared Work Board, ADR-12)."""

from sourdough.company.collab.messenger import (
    MessengerService,
    PostMessageInput,
    PostMessageResult,
    extract_mentions,
)
from sourdough.company.collab.publish import PublishCoordinator, PublishFlowInput
from sourdough.company.collab.work_board import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardHooks,
    WorkBoardService,
    WorkItemDetails,
)

__all__ = [
    "CreateWorkInput",
    "MessengerService",
    "PostMessageInput",
    "PostMessageResult",
    "PublishCoordinator",
    "PublishFlowInput",
    "UpdateWorkInput",
    "WorkBoardHooks",
    "WorkBoardService",
    "WorkItemDetails",
    "extract_mentions",
]

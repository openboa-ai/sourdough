"""Domain-neutral Company Collaboration Layer (Messenger + Shared Work Board, ADR-12)."""

from sourdough.company.collab.messenger import (
    MessengerService,
    PostMessageInput,
    PostMessageResult,
    extract_mentions,
)
from sourdough.company.collab.work_board import (
    CreateWorkInput,
    UpdateWorkInput,
    WorkBoardService,
    WorkItemDetails,
)

__all__ = [
    "CreateWorkInput",
    "MessengerService",
    "PostMessageInput",
    "PostMessageResult",
    "UpdateWorkInput",
    "WorkBoardService",
    "WorkItemDetails",
    "extract_mentions",
]

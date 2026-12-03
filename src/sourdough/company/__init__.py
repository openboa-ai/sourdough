"""Sourdough Company OS domain package (Tier 1, strict DIP over foundation/contracts/)."""

from sourdough.company.dispatcher import CompanyDispatcher, DispatcherHooks, DispatchOutcome

__all__ = ["CompanyDispatcher", "DispatchOutcome", "DispatcherHooks"]

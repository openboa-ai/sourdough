"""Connected end-to-end flow proving unified Always-On Agent lifecycle (Phases 2A -> 2B -> 2C).

Exercises all 3 zones deterministically at $0 cost via real ResidentCompanyService,
loopback CompanyLLMProxy, CompanyProxyAdapter, TradingDomain, sidecar FTS5,
canonical JSONL sessions, 2-stage compaction, Tier 4 idle Dreaming (gpt-6-luna),
and shared procedural skill promotion & rollback.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from time import time_ns
from typing import Any

from sourdough.company import InMemoryCompanyVault, interactions
from sourdough.company.memory_index import MemoryIndexStore
from sourdough.foundation import desk_fs
from sourdough.foundation.contracts import CallerPrincipal
from sourdough.resident import ResidentCompanyService, found_company_store


class ConnectedFlow(unittest.TestCase):
    def test_end_to_end(self) -> None:
        """Founding -> kickoff + memory + trading -> deferred approval resume -> 2-stage compaction -> Tier 4 Dream -> skill promotion & rollback."""
        old_openai_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-e2e-mock-token"
        try:
            self._run_full_connected_flow()
        finally:
            if old_openai_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old_openai_key

    def _run_full_connected_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store_path = root / "company.sqlite"
            founded = found_company_store(
                store_path=store_path,
                company_name="Always-On E2E Co",
                founder_runtime_binding={
                    "provider": "openai",
                    "model": "gpt-6.2-sol",
                    "adapter": "company_proxy",
                    "profile_id": "default",
                },
                initial_capital_minor=50_000_000,
                timer_interval_seconds=900,
                enable_trading_domain=True,
                grant_founder_trading=True,
                lease_dir=root / "leases",
            )
            cid = str(founded["company"]["principal_id"])
            board_id = str(founded["board"]["principal_id"])
            founder_id = str(founded["founder"]["principal_id"])
            founder_desk = desk_fs.resolve_desk_root(
                root, str(founded["founder"]["desk_path"]), principal_id=founder_id
            )
            board = CallerPrincipal(company_id=cid, principal_id=board_id, kind="board")

            # Telemetry captured by deterministic loopback proxy forwarder.
            seen_cache_keys: list[str] = []
            seen_prefix_hashes: list[str] = []
            seen_dream_models: list[str] = []
            seen_offloaded_marker = [False]
            seen_flush_prompt = [False]
            seen_analyst_resumed_history = [False]
            permission_apr_id = [""]
            skill_apr_id = [""]
            large_artifact_id = [""]
            book_id = "book-e2e"

            # Per-run turn counter inside the mock forwarder so multi-step tool shifts are deterministic.
            run_steps: dict[str, int] = {}

            def _mock_openai_forward(
                payload: dict[str, Any], api_key: str
            ) -> dict[str, Any]:
                self.assertEqual(api_key, "test-e2e-mock-token")
                agent_id = str(payload["agent_id"])
                run_id = str(payload["run_id"])
                model = str(payload["model"])
                messages: list[dict[str, Any]] = list(payload.get("messages") or [])
                tools: list[dict[str, Any]] = list(payload.get("tools") or [])
                tool_names = {str(t.get("name") or "") for t in tools}

                last_user_text = ""
                for m in reversed(messages):
                    if m.get("role") == "user":
                        last_user_text = str(m.get("content") or "")
                        break

                # Detect Pre-Compaction Memory Flush turn (bounded tool subset + flush prompt).
                if "Context compaction imminent." in last_user_text:
                    seen_flush_prompt[0] = True
                    tool_msgs_after = [
                        m for m in messages[-3:] if m.get("role") == "tool"
                    ]
                    if not tool_msgs_after:
                        return {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"flush_{run_id}",
                                    "name": "desk.write",
                                    "arguments": {
                                        "path": "memory/topics/compacted-notes.md",
                                        "content": "# Compacted Notes\n- Preserved prior channel context before compaction.\n",
                                    },
                                }
                            ],
                            "usage": {
                                "input_tokens": 180,
                                "cached_input_tokens": 120,
                                "output_tokens": 30,
                            },
                        }
                    return {
                        "content": "Flushed durable notes before compaction.",
                        "tool_calls": [],
                        "usage": {
                            "input_tokens": 200,
                            "cached_input_tokens": 120,
                            "output_tokens": 15,
                        },
                    }

                # Detect Tier 4 Dreaming shift (stage.* tools only).
                if "stage.write" in tool_names:
                    seen_dream_models.append(model)
                    step = run_steps.get(run_id, 0)
                    run_steps[run_id] = step + 1
                    if step == 0:
                        return {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": f"dr1_{run_id}",
                                    "name": "stage.write",
                                    "arguments": {
                                        "path": "memory/topics/risk-policy.md",
                                        "content": (
                                            "# Risk Policy\n"
                                            + (
                                                "- Always verify live quote freshness and position sizing limits.\n"
                                                * 10
                                            )
                                        ),
                                    },
                                },
                                {
                                    "id": f"dr2_{run_id}",
                                    "name": "stage.write",
                                    "arguments": {
                                        "path": "memory/procedures/order-safety.md",
                                        "content": (
                                            "# Order Safety\n\n"
                                            "## When to Use\nBefore submitting sandbox or live orders.\n\n"
                                            "## When NOT to Use\nDuring read-only research shifts.\n\n"
                                            "## Procedure\n1. Read live quote.\n2. Verify book cash.\n"
                                        ),
                                    },
                                },
                                {
                                    "id": f"dr3_{run_id}",
                                    "name": "stage.write",
                                    "arguments": {
                                        "path": "MEMORY.md",
                                        "content": (
                                            "# Founder Memory\n"
                                            "- 2026-11-30: opened book-e2e and hired agent-analyst.\n"
                                            "- Board directive: always verify quote freshness.\n"
                                            "- Detailed policy moved to memory/topics/risk-policy.md.\n"
                                            "- Procedure: memory/procedures/order-safety.md.\n"
                                        ),
                                    },
                                },
                                {
                                    "id": f"dr4_{run_id}",
                                    "name": "stage.delete",
                                    "arguments": {
                                        "path": "memory/tasks/initial-setup.md"
                                    },
                                },
                            ],
                            "usage": {
                                "input_tokens": 250,
                                "cached_input_tokens": 150,
                                "output_tokens": 90,
                            },
                        }
                    return {
                        "content": "Dream consolidation complete: anchored dates, pruned setup task, distilled order-safety procedure.",
                        "tool_calls": [],
                        "usage": {
                            "input_tokens": 260,
                            "cached_input_tokens": 180,
                            "output_tokens": 25,
                        },
                    }

                # Check if any tool message contains Stage 1 OFFLOADED marker.
                for m in messages:
                    if m.get("role") == "tool" and "[OFFLOADED:" in str(
                        m.get("content") or ""
                    ):
                        seen_offloaded_marker[0] = True

                step = run_steps.get(run_id, 0)
                run_steps[run_id] = step + 1

                # --- FOUNDER SHIFTS ---
                if agent_id == founder_id:
                    # Shift 1: Initial autonomous timer:due kickoff -> memory R/W + trading in SAME shift!
                    if "`timer:due`" in last_user_text:
                        if step == 0:
                            long_policy = (
                                "- Always verify live quote freshness and position sizing limits.\n"
                                * 10
                            )
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"k1_{run_id}",
                                        "name": "desk.write",
                                        "arguments": {
                                            "path": "MEMORY.md",
                                            "content": (
                                                "# Founder Memory\n"
                                                "- Yesterday we prepared book-e2e launch.\n"
                                                "- Board directive: always verify quote freshness.\n"
                                                f"{long_policy}"
                                            ),
                                        },
                                    },
                                    {
                                        "id": f"k2_{run_id}",
                                        "name": "desk.write",
                                        "arguments": {
                                            "path": "memory/tasks/initial-setup.md",
                                            "content": "# Initial Setup\n- Open book-e2e and hire analyst.\n",
                                        },
                                    },
                                ],
                                "usage": {
                                    "input_tokens": 300,
                                    "cached_input_tokens": 0,
                                    "output_tokens": 80,
                                },
                            }
                        if step == 1:
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"k3_{run_id}",
                                        "name": "desk.search",
                                        "arguments": {"query": "book-e2e"},
                                    },
                                    {
                                        "id": f"k4_{run_id}",
                                        "name": "trading.book.open",
                                        "arguments": {
                                            "book_id": book_id,
                                            "name": "E2E Sandbox Book",
                                            "environment": "sandbox",
                                            "initial_cash_minor": 10_000_000,
                                        },
                                    },
                                    {
                                        "id": f"k5_{run_id}",
                                        "name": "trading.quote.read",
                                        "arguments": {"instrument_id": "BTC-USDT"},
                                    },
                                    {
                                        "id": f"k6_{run_id}",
                                        "name": "trading.order.submit",
                                        "arguments": {
                                            "book_id": book_id,
                                            "instrument_id": "BTC-USDT",
                                            "side": "buy",
                                            "quantity": 1,
                                            "limit_price_minor": 100_000,
                                            "idempotency_key": f"founder-init-ord-{run_id}",
                                        },
                                    },
                                ],
                                "usage": {
                                    "input_tokens": 350,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 90,
                                },
                            }
                        if step == 2:
                            # Assert memory search + external trading order ALL succeeded in same shift!
                            tool_res = [
                                json.loads(str(m.get("content") or "{}"))
                                for m in messages[-4:]
                                if m.get("role") == "tool"
                            ]
                            for tr in tool_res:
                                self.assertTrue(tr.get("ok"), tr)
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"k7_{run_id}",
                                        "name": "principal.hire",
                                        "arguments": {
                                            "principal_id": "agent-analyst",
                                            "display_name": "Nora Analyst",
                                            "title": "Research Analyst",
                                            "role_names": ["employee"],
                                            "runtime_binding": {
                                                "provider": "openai",
                                                "model": "gpt-6.2-sol",
                                                "adapter": "company_proxy",
                                                "profile_id": "default",
                                            },
                                        },
                                    },
                                    {
                                        "id": f"k8_{run_id}",
                                        "name": "timer.create",
                                        "arguments": {
                                            "timer_kind": "schedule",
                                            "label": "operating",
                                            "interval_seconds": 3600,
                                        },
                                    },
                                ],
                                "usage": {
                                    "input_tokens": 400,
                                    "cached_input_tokens": 250,
                                    "output_tokens": 70,
                                },
                            }
                        if step == 3:
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"k9_{run_id}",
                                        "name": "channel.post",
                                        "arguments": {
                                            "channel_id": "dm:agent-analyst",
                                            "body": "Welcome! Request trading permission and place 1 BTC-USDT sandbox buy.",
                                        },
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 420,
                                    "cached_input_tokens": 300,
                                    "output_tokens": 40,
                                },
                            }
                        return {
                            "content": "Kickoff complete: memory initialized, book-e2e order filled, analyst hired.",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 440,
                                "cached_input_tokens": 320,
                                "output_tokens": 20,
                            },
                        }

                    # Shift 3A: Channel general Turn 1 -> publish + read >9KiB artifact (Stage 1 offload)
                    if "PHASE_3A_OFFLOAD" in last_user_text:
                        seen_cache_keys.append(
                            str(payload.get("cache_scope_key") or "")
                        )
                        seen_prefix_hashes.append(
                            str(payload.get("stable_prefix_sha256") or "")
                        )
                        if step == 0:
                            big_body = "Research ledger line entry.\n" * 400  # >10 KiB
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"artpub_{run_id}",
                                        "name": "artifact.publish",
                                        "arguments": {
                                            "title": "Large Research Dump",
                                            "kind": "report",
                                            "visibility": "company",
                                            "content": big_body,
                                        },
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 300,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 60,
                                },
                            }
                        if step == 1:
                            pub_out = json.loads(
                                str(messages[-1].get("content") or "{}")
                            )
                            self.assertTrue(pub_out.get("ok"), pub_out)
                            large_artifact_id[0] = pub_out["data"]["artifact"][
                                "artifact_id"
                            ]
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"artread_{run_id}",
                                        "name": "artifact.read",
                                        "arguments": {
                                            "artifact_id": large_artifact_id[0]
                                        },
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 340,
                                    "cached_input_tokens": 220,
                                    "output_tokens": 30,
                                },
                            }
                        return {
                            "content": "Large research dump published and offloaded cleanly.",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 380,
                                "cached_input_tokens": 240,
                                "output_tokens": 20,
                            },
                        }

                    # Shift 3B: Channel general Turn 2 (verify identical stable_prefix_sha256 & cache key)
                    if "PHASE_3B_CACHE" in last_user_text:
                        seen_cache_keys.append(
                            str(payload.get("cache_scope_key") or "")
                        )
                        seen_prefix_hashes.append(
                            str(payload.get("stable_prefix_sha256") or "")
                        )
                        return {
                            "content": "Acknowledged Phase 3B in the same general channel thread.",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 410,
                                "cached_input_tokens": 350,
                                "output_tokens": 25,
                            },
                        }

                    # Shift 3C: Channel general Turn 3 (triggers Stage 2 Flush + Compaction)
                    if "PHASE_3C_COMPACT" in last_user_text:
                        return {
                            "content": "Compaction cycle completed cleanly.",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 300,
                                "cached_input_tokens": 200,
                                "output_tokens": 20,
                            },
                        }

                    # Shift 5: Propose shared skill order-safety after Dreaming
                    if "PHASE_5_SKILL_PROPOSE" in last_user_text:
                        if step == 0:
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"skp_{run_id}",
                                        "name": "skill.propose",
                                        "arguments": {
                                            "slug": "order-safety",
                                            "delta_kind": "ADD",
                                            "audience_scope": "company",
                                            "title": "Order Safety Protocol",
                                            "description": "Always check fresh quotes and book cash before order submission",
                                            "instructions": "1. Call trading.quote.read.\n2. Confirm book cash covers order size.",
                                            "source_episode_refs": [
                                                "memory/2026-12-01.md#L1-L8"
                                            ],
                                            "negative_triggers": [
                                                "Do not invoke during read-only research shifts."
                                            ],
                                            "falsification_criteria": [
                                                "Revert if quote checks add false-positive rejections."
                                            ],
                                        },
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 280,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 70,
                                },
                            }
                        sk_out = json.loads(str(messages[-1].get("content") or "{}"))
                        self.assertTrue(sk_out.get("ok"), sk_out)
                        skill_apr_id[0] = sk_out["data"]["approval"]["approval_id"]
                        return {
                            "content": f"Proposed shared skill order-safety ({skill_apr_id[0]}).",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 310,
                                "cached_input_tokens": 200,
                                "output_tokens": 20,
                            },
                        }

                # --- ANALYST SHIFTS ---
                if agent_id == "agent-analyst":
                    desired_order = {
                        "book_id": book_id,
                        "instrument_id": "BTC-USDT",
                        "side": "buy",
                        "quantity": 1,
                        "limit_price_minor": 100_000,
                        "idempotency_key": "e2e-order-1",
                    }
                    # Shift 2A: Wakes on DM -> policy_denied -> opens permission approval with deferred_action
                    if "`message:posted`" in last_user_text:
                        if step == 0:
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"an_deny_{run_id}",
                                        "name": "trading.order.submit",
                                        "arguments": desired_order,
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 220,
                                    "cached_input_tokens": 0,
                                    "output_tokens": 40,
                                },
                            }
                        if step == 1:
                            denied_res = json.loads(
                                str(messages[-1].get("content") or "{}")
                            )
                            self.assertFalse(denied_res.get("ok"))
                            self.assertEqual(denied_res.get("code"), "policy_denied")
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"an_apr_{run_id}",
                                        "name": "approval.create",
                                        "arguments": {
                                            "approval_kind": "permission",
                                            "action_pattern": "trading.order.submit",
                                            "resource_pattern": "*",
                                            "ttl_seconds": 3600,
                                            "justification": "Execute delegated sandbox BTC-USDT buy",
                                            "deferred_action": "trading.order.submit",
                                            "deferred_args": desired_order,
                                        },
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 260,
                                    "cached_input_tokens": 150,
                                    "output_tokens": 60,
                                },
                            }
                        apr_res = json.loads(str(messages[-1].get("content") or "{}"))
                        self.assertTrue(apr_res.get("ok"), apr_res)
                        permission_apr_id[0] = apr_res["data"]["approval"][
                            "approval_id"
                        ]
                        return {
                            "content": f"Requested JIT trading permission ({permission_apr_id[0]}).",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 290,
                                "cached_input_tokens": 180,
                                "output_tokens": 25,
                            },
                        }

                    # Shift 2B: Wakes on approval:decided -> RESUMES same DM thread & executes deferred order!
                    if "`approval:decided`" in last_user_text:
                        prior_texts = " ".join(
                            str(m.get("content") or "") for m in messages
                        )
                        if "Welcome! Request trading permission" in prior_texts:
                            seen_analyst_resumed_history[0] = True
                        if step == 0:
                            return {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"an_exec_{run_id}",
                                        "name": "trading.order.submit",
                                        "arguments": desired_order,
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 320,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 45,
                                },
                            }
                        ord_res = json.loads(str(messages[-1].get("content") or "{}"))
                        self.assertTrue(ord_res.get("ok"), ord_res)
                        return {
                            "content": "Resumed thread with JIT Grant and filled delegated BTC-USDT order.",
                            "tool_calls": [],
                            "usage": {
                                "input_tokens": 350,
                                "cached_input_tokens": 220,
                                "output_tokens": 20,
                            },
                        }

                return {
                    "content": "No-op shift complete.",
                    "tool_calls": [],
                    "usage": {
                        "input_tokens": 100,
                        "cached_input_tokens": 50,
                        "output_tokens": 10,
                    },
                }

            svc = ResidentCompanyService(
                store_path=store_path,
                company_id=cid,
                vault=InMemoryCompanyVault(),
                socket_dir=root / "socks",
                lease_dir=root / "leases",
                enable_trading_domain=True,
                start_control_plane=False,
                start_llm_proxy=True,
                max_parallel_agents=1,
            )
            svc.start(run_background_loop=False)
            try:
                assert svc._llm_proxy is not None  # noqa: SLF001
                assert svc._runner is not None  # noqa: SLF001
                svc._llm_proxy._forwarders["openai"] = _mock_openai_forward  # noqa: SLF001
                proxy_adapter = svc._runner.registry.resolve("company_proxy")  # noqa: SLF001

                t0 = time_ns()
                # 1. Autonomous Founder kickoff (timer:due): Desk memory R/W + FTS5 + Trading in SAME shift!
                r1 = svc.tick_once(now_ns=t0)
                self.assertEqual(r1["executed"], 1)
                self.assertEqual(
                    desk_fs.read_dream_state(founder_desk)[
                        "completed_shifts_since_dream"
                    ],
                    1,
                )
                daily_files = list((founder_desk / "memory").glob("20*.md"))
                self.assertGreaterEqual(len(daily_files), 1)

                # 2A. Analyst wakes on DM -> denied -> opens permission approval with _origin_thread_key.
                r2 = svc.tick_once(now_ns=t0 + 1_000_000_000)
                self.assertEqual(r2["executed"], 1)
                self.assertTrue(permission_apr_id[0])

                # Board approves permission -> issues JIT Grant + emits approval:decided!
                dec_perm = svc.gateway.call(
                    board,
                    "approval.decide",
                    {
                        "approval_id": permission_apr_id[0],
                        "expected_revision": 1,
                        "decision": "approve",
                    },
                    call_id="board-approve-analyst-perm",
                )
                self.assertTrue(dec_perm.ok, dec_perm.error_message)

                # 2B. Analyst resumes SAME DM session thread (ch_dm_agent-analyst) with JIT Grant expansion!
                r2b = svc.tick_once(now_ns=t0 + 2_000_000_000)
                self.assertEqual(r2b["executed"], 1)
                self.assertTrue(seen_analyst_resumed_history[0])

                analyst_desk = desk_fs.resolve_desk_root(
                    root,
                    str(
                        svc.conn.execute(
                            "SELECT desk_path FROM principal WHERE company_id = ? AND principal_id = 'agent-analyst'",
                            (cid,),
                        ).fetchone()["desk_path"]
                    ),
                    principal_id="agent-analyst",
                )
                dm_thread_key = desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref="channel:dm:agent-analyst",
                    payload={},
                    run_id="check",
                )
                dm_session_file = (
                    analyst_desk / ".harness" / "sessions" / f"{dm_thread_key}.jsonl"
                )
                self.assertTrue(dm_session_file.is_file())
                dm_entries = [
                    json.loads(line)
                    for line in dm_session_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                dm_turns = [e for e in dm_entries if e.get("type") == "turn"]
                self.assertEqual(len(dm_turns), 2)
                self.assertEqual(
                    len([e for e in dm_entries if e.get("type") == "rollover"]), 0
                )

                # 3A. Board posts to channel:general -> Stage 1 >8KiB tool offload + prompt cache key!
                p3a = svc.gateway.call(
                    board,
                    "channel.post",
                    {
                        "channel_id": "general",
                        "body": f"@{founder_id} PHASE_3A_OFFLOAD please publish and inspect report.",
                    },
                    call_id="board-post-3a",
                )
                self.assertTrue(p3a.ok, p3a.error_message)
                r3a = svc.tick_once(now_ns=t0 + 3_000_000_000)
                self.assertEqual(r3a["executed"], 1)
                self.assertTrue(seen_offloaded_marker[0])
                offload_logs = list((founder_desk / ".harness" / "logs").rglob("*.txt"))
                self.assertGreaterEqual(len(offload_logs), 1)

                # 3B. Second message on channel:general -> identical stable_prefix_sha256 & cache_scope_key!
                p3b = svc.gateway.call(
                    board,
                    "channel.post",
                    {
                        "channel_id": "general",
                        "body": f"@{founder_id} PHASE_3B_CACHE confirm thread continuity.",
                    },
                    call_id="board-post-3b",
                )
                self.assertTrue(p3b.ok, p3b.error_message)
                r3b = svc.tick_once(now_ns=t0 + 4_000_000_000)
                self.assertEqual(r3b["executed"], 1)
                self.assertGreaterEqual(len(seen_prefix_hashes), 2)
                self.assertEqual(len(set(seen_prefix_hashes)), 1)
                self.assertEqual(len(set(seen_cache_keys)), 1)

                # 3C. Third message on channel:general with tight budget -> triggers Stage 2 Flush + compaction!
                proxy_adapter._context_budget_tokens = 2_000  # noqa: SLF001
                try:
                    p3c = svc.gateway.call(
                        board,
                        "channel.post",
                        {
                            "channel_id": "general",
                            "body": f"@{founder_id} PHASE_3C_COMPACT summarize older channel history.",
                        },
                        call_id="board-post-3c",
                    )
                    self.assertTrue(p3c.ok, p3c.error_message)
                    r3c = svc.tick_once(now_ns=t0 + 5_000_000_000)
                    self.assertEqual(r3c["executed"], 1)
                finally:
                    proxy_adapter._context_budget_tokens = 128_000  # noqa: SLF001

                self.assertTrue(seen_flush_prompt[0])
                self.assertTrue(
                    (
                        founder_desk / "memory" / "topics" / "compacted-notes.md"
                    ).is_file()
                )
                gen_thread_key = desk_fs.derive_thread_key(
                    topic="message:posted",
                    resource_ref="channel:general",
                    payload={},
                    run_id="check",
                )
                gen_session_file = (
                    founder_desk / ".harness" / "sessions" / f"{gen_thread_key}.jsonl"
                )
                gen_entries = [
                    json.loads(line)
                    for line in gen_session_file.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    if line.strip()
                ]
                self.assertTrue(
                    any(e.get("type") == "compaction" for e in gen_entries),
                    gen_entries,
                )

                # 4. Company is now idle and Founder has completed >= 3 shifts -> Tier 4 Dreaming runs on employee's own configured model!
                self.assertGreaterEqual(
                    desk_fs.read_dream_state(founder_desk)[
                        "completed_shifts_since_dream"
                    ],
                    3,
                )
                r4 = svc.tick_once(now_ns=t0 + 6_000_000_000)
                self.assertEqual(r4["executed"], 1)
                self.assertEqual(seen_dream_models, ["gpt-6.2-sol", "gpt-6.2-sol"])
                self.assertIn("2026-11-30", (founder_desk / "MEMORY.md").read_text())
                self.assertFalse(
                    (founder_desk / "memory" / "tasks" / "initial-setup.md").exists()
                )
                self.assertTrue(
                    (
                        founder_desk / "memory" / "procedures" / "order-safety.md"
                    ).is_file()
                )
                self.assertEqual(
                    desk_fs.read_dream_state(founder_desk)[
                        "completed_shifts_since_dream"
                    ],
                    0,
                )
                self.assertIsNotNone(
                    desk_fs.read_dream_state(founder_desk)["last_version_id"]
                )
                # Sidecar FTS5 rebuilt automatically post-Dream!
                dream_hits = MemoryIndexStore(root).search(
                    cid, founder_id, founder_desk, "Order Safety"
                )
                self.assertTrue(
                    any(
                        h["path"] == "memory/procedures/order-safety.md"
                        for h in dream_hits["matches"]
                    )
                )

                # 5. Shared procedural skill promotion (skill.propose -> Board approval -> all Desks -> skill.rollback)!
                p5 = svc.gateway.call(
                    board,
                    "channel.post",
                    {
                        "channel_id": "general",
                        "body": f"@{founder_id} PHASE_5_SKILL_PROPOSE promote order-safety to company skill.",
                    },
                    call_id="board-post-5",
                )
                self.assertTrue(p5.ok, p5.error_message)
                r5 = svc.tick_once(now_ns=t0 + 7_000_000_000)
                self.assertEqual(r5["executed"], 1)
                self.assertTrue(skill_apr_id[0])

                dec_skill = svc.gateway.call(
                    board,
                    "approval.decide",
                    {
                        "approval_id": skill_apr_id[0],
                        "expected_revision": 1,
                        "decision": "approve",
                    },
                    call_id="board-approve-order-safety",
                )
                self.assertTrue(dec_skill.ok, dec_skill.error_message)
                for desk in (founder_desk, analyst_desk):
                    self.assertTrue(
                        (desk / "skills" / "order-safety" / "SKILL.md").is_file()
                    )
                    self.assertIn("`order-safety`", (desk / "AGENTS.md").read_text())

                # Roll back shared skill -> quarantined to rev=2 deprecated & removed from BOTH Desks!
                rb_skill = svc.gateway.call(
                    board,
                    "skill.rollback",
                    {
                        "slug": "order-safety",
                        "expected_revision": 1,
                        "reason": "e2e rollback verification",
                    },
                    call_id="board-rollback-order-safety",
                )
                self.assertTrue(rb_skill.ok, rb_skill.error_message)
                self.assertEqual(rb_skill.data["artifact"]["revision"], 2)
                self.assertEqual(rb_skill.data["resolution"]["status"], "deprecated")
                for desk in (founder_desk, analyst_desk):
                    self.assertFalse(
                        (desk / "skills" / "order-safety" / "SKILL.md").exists()
                    )
                self.assertEqual(
                    interactions.list_active_skill_artifacts(
                        svc.conn, cid, artifact_dir=root / "artifacts"
                    ),
                    {},
                )
            finally:
                svc.stop()


if __name__ == "__main__":
    unittest.main()

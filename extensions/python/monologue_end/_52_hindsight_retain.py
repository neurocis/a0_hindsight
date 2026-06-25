"""
Hindsight Retain Extension
After the core memory plugin memorizes fragments, this extension
also retains them to Hindsight for semantic enrichment.

Runs at priority _52 (after _50_memorize_fragments and _51_memorize_solutions).

Uses asyncio.create_task() instead of DeferredTask to avoid
'Timeout context manager should be used inside a task' errors.
DeferredTask creates a separate background event loop thread,
which causes asyncio.timeout() (used internally by httpx/aiohttp
in Python 3.11+) to fail because the HTTP client sessions and
asyncio timeout contexts are bound to the main loop.
"""

import asyncio
import os
import sys
from helpers import errors, plugins
from helpers.extension import Extension
from helpers.dirty_json import DirtyJson
from helpers.history import output_text as history_output_text
from agent import LoopData

# Fix import path for hindsight plugin helpers
# Add /a0 to sys.path so that 'usr.plugins.a0_hindsight' can be resolved
plugin_base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
if plugin_base not in sys.path:
    sys.path.insert(0, plugin_base)

from usr.plugins.a0_hindsight.helpers import hindsight_helper
import importlib
importlib.reload(hindsight_helper)  # ensure fresh signatures across hot-reloads

class HindsightRetain(Extension):

    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return

        context = self.agent.context
        if not hasattr(context, "agent0"):
            return
        # Check if hindsight_client is available before proceeding
        if not hindsight_helper.is_hindsight_client_available():
            return

        if not hindsight_helper.is_configured(context):
            return

        config = hindsight_helper._get_plugin_config(self.agent)
        if not config.get("hindsight_retain_enabled", True):
            return

        # Reliability over fire-and-forget: await the retain work with a bounded
        # timeout. create_task() can be cancelled when the agent turn finishes,
        # which silently drops memories even though retain is enabled.
        retain_timeout = float(config.get("hindsight_retain_timeout", 60) or 60)
        try:
            await asyncio.wait_for(
                self._retain_to_hindsight(
                    self.agent,
                    context,
                    loop_data,
                    config,
                ),
                timeout=retain_timeout,
            )
        except asyncio.TimeoutError:
            context.log.log(
                type="warning",
                heading=f"Hindsight retain timed out after {retain_timeout}s",
                content="Retain did not complete; cursor was not advanced so the next turn can retry.",
            )

    @staticmethod
    async def _retain_to_hindsight(agent, context, loop_data, config):
        """Background task: extract knowledge and store in Hindsight.
        
        Only processes NEW messages since the last retain cycle to avoid
        O(N²) token growth and duplicate memories (GitHub #2 Bug 2).
        """
        try:
            log_item = context.log.log(
                type="util",
                heading="Retaining to Hindsight...",
            )

            # Delta tracking: only extract from messages added since last retain
            if not hasattr(context, '_hindsight'):
                context._hindsight = {}
            last_idx = context._hindsight.get('last_retain_idx', 0)
            # Get flattened output messages via History's public API
            # History has no .messages attribute — messages are spread across
            # .bulks, .topics, and .current. The .output() method returns the
            # canonical flat list[OutputMessage].
            all_output = agent.history.output()
            if last_idx >= len(all_output):
                log_item.update(heading="No new messages to retain to Hindsight.")
                return
            
            new_output = all_output[last_idx:]
            if not new_output:
                log_item.update(heading="No new messages to retain to Hindsight.")
                return

            # Format new messages as text using the history module's output_text().
            # By default, send the rich raw delta directly to Hindsight. Hindsight
            # retain already extracts facts/entities/relations server-side, while
            # the extra utility-model preprocessing has historically failed or
            # returned [] and caused automatic memory writes to stop.
            msgs_text = history_output_text(new_output).strip()
            if not msgs_text:
                log_item.update(heading="Empty message delta for Hindsight retain.")
                return

            use_preprocess = bool(config.get("hindsight_retain_use_utility_extract", False))
            memories = [msgs_text]

            if use_preprocess:
                system = agent.read_prompt("hindsight.retain_extract.sys.md")
                memories_json = await agent.call_utility_model(
                    system=system,
                    message=msgs_text,
                    background=True,
                )

                if memories_json and isinstance(memories_json, str) and memories_json.strip():
                    try:
                        parsed = DirtyJson.parse_string(memories_json.strip())
                        if parsed is None:
                            memories = [msgs_text]
                        elif isinstance(parsed, list):
                            memories = parsed or [msgs_text]
                        elif isinstance(parsed, str):
                            memories = [parsed]
                        elif isinstance(parsed, dict):
                            memories = [str(parsed)]
                        else:
                            memories = [msgs_text]
                    except Exception as e:
                        log_item.update(
                            heading="Hindsight retain preprocess parse failed; retaining raw delta",
                            content=f"{type(e).__name__}: {e}",
                        )
                        memories = [msgs_text]

            # Retain each memory to Hindsight
            retained = 0
            failed = 0
            for memory in memories:
                content = str(memory).strip()
                if not content:
                    continue

                success = await hindsight_helper.retain_memory(
                    context=context,
                    content=content,
                    agent=agent,
                )
                if success:
                    retained += 1
                else:
                    failed += 1

            bank_id = hindsight_helper.get_bank_id(context, agent=agent)
            
            # Update delta tracking index after successful retention
            context._hindsight['last_retain_idx'] = len(all_output)
            
            log_item.update(
                heading=f"Hindsight: {retained} memories retained to bank '{bank_id}'",
                content=f"Retained: {retained}, Failed: {failed}, New msgs processed: {len(new_output)}",
            )

        except Exception as e:
            try:
                err = errors.format_error(e)
                context.log.log(
                    type="warning",
                    heading="Hindsight retain background error",
                    content=err,
                )
            except Exception:
                pass

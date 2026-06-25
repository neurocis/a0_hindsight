"""
Hindsight Reflect Context Injection Extension
Injects cached disposition-aware context from Hindsight reflect into the
agent's system prompt and refreshes it in the background.

Reflect must not block system-prompt construction. The previous synchronous
wait_for() path caused visible chat warnings such as
"Reflect context timed out after 15s; skipping...". This hook now uses the
last completed cached reflect result, schedules a refresh task when needed,
and returns immediately.
"""

import asyncio
import os
import sys
import time
from agent import AgentContext
from helpers.extension import Extension
from helpers import errors

# Fix import path for hindsight plugin helpers
plugin_base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
if plugin_base not in sys.path:
    sys.path.insert(0, plugin_base)

from usr.plugins.a0_hindsight.helpers import hindsight_helper
import importlib
importlib.reload(hindsight_helper)  # ensure fresh signatures across hot-reloads

DEFAULT_REFLECT_TIMEOUT = 15
_reflect_refresh_tasks = {}


class HindsightReflect(Extension):

    async def execute(self, system_prompt: list[str] = [], **kwargs):
        """Add cached Hindsight reflect context and schedule background refresh."""
        context: AgentContext = self.agent.context

        if not hasattr(context, "agent0"):
            return
        if not hindsight_helper.is_configured(context):
            return

        try:
            config = hindsight_helper._get_plugin_config(self.agent)
            if not config.get("hindsight_reflect_enabled", True):
                return

            history_text = self.agent.history.output_text()[-2000:]
            if not history_text or len(history_text.strip()) <= 3:
                return

            query = f"Based on the current conversation, what relevant context should I know?\n\n{history_text}"
            bank_id = hindsight_helper.get_bank_id(context, agent=self.agent)
            cache_key = f"{bank_id}:{getattr(context, 'id', 'default')}"
            cache_ttl = float(config.get("hindsight_cache_ttl", 120) or 120)

            # Inject only already-completed cached context. Never wait here.
            cached = getattr(hindsight_helper, "_reflect_cache", {}).get(cache_key)
            if cached:
                cached_time, cached_content = cached
                if cached_content and time.time() - cached_time < cache_ttl:
                    prompt = self.agent.read_prompt(
                        "hindsight.reflect.md",
                        hindsight_context=cached_content,
                    )
                    system_prompt.append(prompt)

            # Refresh in the background if no active refresh is running.
            task = _reflect_refresh_tasks.get(cache_key)
            if task is None or task.done():
                _reflect_refresh_tasks[cache_key] = asyncio.create_task(
                    self._refresh_reflect_context(context, query, config)
                )

        except Exception as e:
            hindsight_helper._log(context, f"Reflect cache scheduling error (non-fatal): {e}", "error")

    async def _refresh_reflect_context(self, context: AgentContext, query: str, config: dict):
        """Background refresh of reflect cache. Timeout is non-fatal and quiet."""
        timeout = float(config.get("hindsight_reflect_timeout", DEFAULT_REFLECT_TIMEOUT) or DEFAULT_REFLECT_TIMEOUT)
        try:
            await asyncio.wait_for(
                hindsight_helper.reflect_context(context, query, agent=self.agent),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            # Do not emit a warning in the chat UI. A stale/missing reflect cache is
            # acceptable; prompt construction must remain non-blocking.
            if config.get("hindsight_debug", False):
                hindsight_helper._log(
                    context,
                    f"Reflect background refresh exceeded {timeout}s; keeping previous cache",
                    "util",
                )
        except Exception as e:
            try:
                err = errors.format_error(e)
            except Exception:
                err = str(e)
            hindsight_helper._log(context, f"Reflect background refresh error (non-fatal): {err}", "error")

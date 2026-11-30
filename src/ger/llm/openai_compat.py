"""Generic OpenAI-compatible Chat Completions client (pure httpx)."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ger.llm.base import (
    EXTRACTION_JSON_SCHEMA,
    BaseLLMClient,
    ExtractedEventBatch,
    build_extraction_system_prompt,
    build_extraction_user_prompt,
    format_region_label,
    parse_extracted_batch,
    register_llm_client,
)

logger = logging.getLogger(__name__)


def _deepseek_search_context(
    data: dict[str, Any],
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Read grounded text and source metadata from a non-streaming web tool response."""
    if data.get("error"):
        raise ValueError("DeepSeek returned a web search generation error")
    choices = data.get("choices") or []
    message = (choices[0].get("message") or {}) if choices else {}
    completed_searches = [
        call
        for step in message.get("server_tool_calls") or []
        for call in step.get("calls") or []
        if call.get("type") == "deepseek_web_search" and call.get("status") == "completed"
    ]
    if not completed_searches:
        raise ValueError("DeepSeek did not complete a web search")

    sources = {
        source["url"]: source
        for call in completed_searches
        for source in call.get("sources") or []
        if source.get("url")
    }
    for annotation in message.get("annotations") or []:
        citation = annotation.get("url_citation") or {}
        if url := citation.get("url"):
            sources.setdefault(url, citation)
    content = message.get("content")
    return content.strip() if isinstance(content, str) else "", sources


@register_llm_client("openai_compat")
class OpenAICompatLLMClient(BaseLLMClient):
    DEFAULT_BASE_URL = "https://api.openai.com/v1"
    DEEPSEEK_BASE_URL = "https://api.deepseek.com"

    @property
    def supports_native_search(self) -> bool:
        return self.config.use_deepseek_search

    async def _post_chat_completion(
        self,
        client: httpx.AsyncClient,
        payload: dict[str, Any],
    ) -> httpx.Response:
        if not self.config.api_key:
            raise ValueError(f"LLM provider '{self.config.id}' missing api_key")
        default_url = self.DEEPSEEK_BASE_URL if self.supports_native_search else self.DEFAULT_BASE_URL
        base_url = (self.config.base_url or default_url).rstrip("/")
        return await client.post(
            f"{base_url}/chat/completions",
            json=payload,
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
            },
            timeout=self.config.timeout_seconds,
        )

    async def extract_events_from_context(
        self,
        client: httpx.AsyncClient,
        *,
        game: str,
        context_text: str,
        timezone_name: str,
        current_local_iso: str,
        region: str = "cn",
        include_types: list[str] | None = None,
        extra_instructions: str = "",
        existing_events_text: str = "",
    ) -> ExtractedEventBatch:
        messages = [
            {
                "role": "system",
                "content": build_extraction_system_prompt(
                    timezone_name, current_local_iso, region=region
                ),
            },
            {
                "role": "user",
                "content": build_extraction_user_prompt(
                    game=game,
                    context_text=context_text,
                    include_types=include_types,
                    extra_instructions=extra_instructions,
                    existing_events_text=existing_events_text,
                ),
            },
        ]

        response_formats: list[dict[str, Any] | None] = [{"type": "json_object"}, None]
        if not self.supports_native_search:
            response_formats.insert(
                0,
                {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "game_event_extraction",
                        "strict": True,
                        "schema": EXTRACTION_JSON_SCHEMA,
                    },
                },
            )

        last_error: Exception | None = None
        for fmt in response_formats:
            payload: dict[str, Any] = {
                "model": self.config.model,
                "messages": messages,
                "temperature": self.config.temperature,
            }
            if fmt is not None:
                payload["response_format"] = fmt

            resp = await self._post_chat_completion(client, payload)
            if resp.status_code == 400 and fmt is not None:
                logger.warning(
                    "LLM '%s' rejected response_format=%s (HTTP 400), falling back",
                    self.config.id,
                    fmt.get("type"),
                )
                last_error = httpx.HTTPStatusError(
                    f"HTTP 400 with response_format={fmt.get('type')}: {resp.text[:300]}",
                    request=resp.request,
                    response=resp,
                )
                continue

            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise ValueError(f"Unexpected non-string message content from LLM '{self.config.id}'")
            return parse_extracted_batch(content)

        assert last_error is not None
        raise last_error

    async def search_and_extract_events(
        self,
        client: httpx.AsyncClient,
        *,
        game: str,
        queries: list[str],
        timezone_name: str,
        current_local_iso: str,
        region: str = "cn",
        include_types: list[str] | None = None,
        extra_instructions: str = "",
        existing_events_text: str = "",
    ) -> ExtractedEventBatch:
        """Run one DeepSeek web tool request per query and extract from the combined evidence."""
        if not self.supports_native_search:
            raise NotImplementedError(f"LLM provider '{self.config.id}' has native search disabled")

        region_desc = format_region_label(region)
        context_blocks: list[str] = []
        sources: dict[str, dict[str, Any]] = {}
        last_error: Exception | None = None
        for query in queries:
            prompt = (
                f"当前时间 {current_local_iso}（{timezone_name}）。\n"
                f"请先使用联网搜索，按以下关键词查找《{game}》{region_desc}的相关公告。\n"
                f"搜索词：{query}\n"
                "只汇报这条查询主题中正在进行或即将开始的内容，优先采用官方公告。"
                "提供活动名称、明确的开始和截止时间及其时区、来源链接。"
                "涉及兑换码时提供已公布的具体兑换码和失效时间，排除单纯的直播预告。"
            )
            payload = {
                "model": self.config.model,
                "messages": [{"role": "user", "content": prompt}],
                "thinking": {"type": "disabled"},
                "tools": [{"type": "deepseek_web_search"}],
            }
            try:
                resp = await self._post_chat_completion(client, payload)
                resp.raise_for_status()
                text, query_sources = _deepseek_search_context(resp.json())
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                logger.warning("DeepSeek web search failed for query '%s': %s", query, exc)
                continue

            context_blocks.append(f"[搜索词] {query}\n{text}")
            for url, source in query_sources.items():
                sources.setdefault(url, source)

        if not context_blocks:
            detail = str(last_error) if last_error else "no search queries"
            raise RuntimeError(f"DeepSeek web search failed for '{game}': {detail}") from last_error

        if sources:
            source_lines = ["[DeepSeek 联网来源]"]
            for url, source in sources.items():
                title = source.get("title")
                source_lines.append(f"- {title}（{url}）" if title and title != url else f"- {url}")
                if published_at := source.get("published_at"):
                    source_lines.append(f"  发布日期：{published_at}")
                if snippet := source.get("snippet"):
                    source_lines.append(f"  摘要：{snippet}")
            context_blocks.append("\n".join(source_lines))

        return await self.extract_events_from_context(
            client,
            game=game,
            context_text="\n\n".join(context_blocks),
            timezone_name=timezone_name,
            current_local_iso=current_local_iso,
            region=region,
            include_types=include_types,
            extra_instructions=extra_instructions,
            existing_events_text=existing_events_text,
        )

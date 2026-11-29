"""LLM adapters: request text -> validated Ticket.

Every adapter sends the ticket's JSON schema to the model (structured outputs), so the
answer is constrained to the schema and the department enum; Pydantic validates it again
and the request is retried if validation still fails. Adapters differ only in how they call
the model (`Extractor.complete`); the backend is picked by `LLM_BACKEND`.
"""

import argparse
import json
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, Protocol

import ollama
import openai
from pydantic import BaseModel, Field, ValidationError

from megatron.departments import DepartmentsConfig
from megatron.examples import ExampleIndex, render_examples
from megatron.prompt import (
    EXAMPLES_INSTRUCTION,
    EXAMPLES_SUFFIX,
    PROMPT_VERSION,
    REQUEST_MARK,
    build_system_prompt,
    build_user_message,
)
from megatron.rules import apply_rules
from megatron.settings import Settings
from megatron.systems import find_systems
from megatron.ticket import (
    Ticket,
    build_ticket_model,
    keep_fallback_alone,
    keep_quoted_identifiers,
)

logger = logging.getLogger(__name__)

Messages = list[dict[str, str]]

STEM = 5  # FakeExtractor: words match by their first letters, so "принтер" = "принтера"
# The health check lists the models instead of generating: no tokens, an answer in
# milliseconds, so a probe every few seconds costs nothing (session 11: the lecture's own
# health check ran the model on every probe).
PING_TIMEOUT = 5.0


class ExtractionError(RuntimeError):
    """The model did not return a valid ticket after all attempts."""


class BackendError(RuntimeError):
    """The model server cannot be used (unreachable, wrong key, unknown model)."""


class Extraction(BaseModel):
    """A ticket with what it took to get it, for evaluation (#12)."""

    ticket: Ticket
    attempts: int
    dropped_identifiers: list[str] = Field(
        description="identifiers the model gave that are not in the request text or do not "
        "look like identifiers (plain words)"
    )
    examples: list[tuple[str, str]] = Field(
        default=[],
        description="solved tickets shown as examples: the start of the text, department",
    )


class Extractor(ABC):
    """Prompt, schema, validation and retry; subclasses only call their model."""

    def __init__(self, config: DepartmentsConfig, model: str, endpoint: str, max_retries: int):
        self.ticket_model = build_ticket_model(config)
        self.system_prompt = build_system_prompt(config)
        self.fallback = config.fallback.id
        self.model = model
        self.endpoint = endpoint
        self.max_retries = max_retries
        self.examples: ExampleIndex | None = None
        self.k = 0

    def use_examples(self, index: ExampleIndex, k: int = 5) -> None:
        """Show the k most similar solved tickets before each request (#67, step 2)."""
        self.examples, self.k = index, k
        self.system_prompt += EXAMPLES_INSTRUCTION

    @property
    def prompt_version(self) -> str:
        return PROMPT_VERSION + (EXAMPLES_SUFFIX if self.examples else "")

    @abstractmethod
    def complete(self, messages: Messages, schema: dict[str, Any]) -> str:
        """Send the chat with the schema as the output format; return the answer text."""

    def ping(self) -> None:
        """Check cheaply that the model server answers; raise `BackendError` if it does not.

        No model call: a backend without a server (fake) is always reachable.
        """
        return None

    def extract(self, text: str) -> Ticket:
        return self.extract_detailed(text).ticket

    def extract_detailed(self, text: str) -> Extraction:
        examples = self.examples.similar(text, self.k) if self.examples else []
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": build_user_message(text, render_examples(examples))},
        ]
        schema = self.ticket_model.model_json_schema()
        for attempt in range(1, self.max_retries + 2):
            content = self.complete(messages, schema)
            try:
                ticket = self.ticket_model.model_validate_json(content)
            except ValidationError as e:
                logger.warning("attempt %d: invalid ticket from %s: %s", attempt, self.model, e)
            else:
                quoted = keep_quoted_identifiers(ticket, text)
                dropped = [i for i in ticket.identifiers if i not in quoted.identifiers]
                checked, rules = apply_rules(quoted, text)
                dropped += rules.shape_dropped
                if dropped:
                    logger.info("dropped identifiers: %s", dropped)
                return Extraction(
                    ticket=keep_fallback_alone(checked, self.fallback),
                    attempts=attempt,
                    dropped_identifiers=dropped,
                    examples=[(e.text[:200], e.expected or "") for e, _ in examples],
                )
        raise ExtractionError(f"{self.model} returned no valid ticket after {attempt} attempts")


class ChatClient(Protocol):
    def chat(self, **kwargs) -> ollama.ChatResponse: ...


class ListClient(Protocol):
    def list(self) -> ollama.ListResponse: ...


class OllamaExtractor(Extractor):
    def __init__(
        self,
        config: DepartmentsConfig,
        settings: Settings,
        client: ChatClient | None = None,
        max_retries: int = 2,
        ping_client: ListClient | None = None,
    ) -> None:
        super().__init__(config, settings.ollama_model, settings.ollama_base_url, max_retries)
        # CPU-only inference can take minutes per request, hence the long timeout.
        self.client = client or ollama.Client(host=settings.ollama_base_url, timeout=600)
        self.ping_client = ping_client or ollama.Client(
            host=settings.ollama_base_url, timeout=PING_TIMEOUT
        )

    def ping(self) -> None:
        """The server answers and has the model pulled (else every request would fail)."""
        try:
            models = self.ping_client.list().models
        except (ollama.ResponseError, ConnectionError) as e:
            raise BackendError(f"Ollama at {self.endpoint}: {type(e).__name__}") from e
        if self.model not in {m.model for m in models}:
            raise BackendError(f"Ollama at {self.endpoint}: model {self.model} is not pulled")

    def complete(self, messages: Messages, schema: dict[str, Any]) -> str:
        try:
            response = self.client.chat(
                model=self.model,
                messages=messages,
                format=schema,
                think=False,
                options={"temperature": 0},
            )
        except (ollama.ResponseError, ConnectionError) as e:
            raise BackendError(f"Ollama at {self.endpoint}: {e}") from e
        return response.message.content or ""


class OpenAIExtractor(Extractor):
    """OpenAI, or any OpenAI-compatible API (OpenRouter, vLLM, LM Studio, ...) via OPENAI_BASE_URL.

    Takes the `chat.completions.create` function rather than the client, so tests can pass a
    plain function instead of faking the SDK's nested client objects.
    """

    def __init__(
        self,
        config: DepartmentsConfig,
        settings: Settings,
        create: Callable[..., Any] | None = None,
        max_retries: int = 2,
        list_models: Callable[[], Any] | None = None,
    ) -> None:
        # Always pass an explicit URL and key: given None, the SDK falls back to the
        # OPENAI_* environment variables, which compose sets to "" when they are unset.
        base_url = settings.openai_base_url or "https://api.openai.com/v1"
        super().__init__(config, settings.openai_model, base_url, max_retries)
        if create is None:
            api_key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else ""
            if not api_key:
                raise BackendError("LLM_BACKEND=openai needs OPENAI_API_KEY")
            client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=120)
            create = client.chat.completions.create
            pinger = client.with_options(timeout=PING_TIMEOUT, max_retries=0)
            list_models = list_models or pinger.models.list
        self.create: Callable[..., Any] = create
        self.list_models = list_models

    def ping(self) -> None:
        """The server answers and takes the key: one request for the list of models."""
        if self.list_models is None:  # tests that pass only `create`
            return
        try:
            self.list_models()
        except openai.APIError as e:
            # The class name only: the SDK's message can echo part of the key.
            raise BackendError(f"{self.endpoint}: {type(e).__name__}") from e

    def complete(self, messages: Messages, schema: dict[str, Any]) -> str:
        try:
            response = self.create(
                model=self.model,
                messages=messages,
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "ticket", "strict": True, "schema": schema},
                },
                temperature=0,
            )
        except openai.APIError as e:
            raise BackendError(f"{self.endpoint}: {e}") from e
        # A refusal comes with content None; an empty answer fails validation and is retried.
        return response.choices[0].message.content or ""


class FakeExtractor(Extractor):
    """No model: departments by keyword match with their tags and names, else the fallback.

    For developing the service without an API key or a GPU, and for its tests. The answer
    still goes through validation and the guardrails like a real one.
    """

    def __init__(self, config: DepartmentsConfig, max_retries: int = 0) -> None:
        super().__init__(config, "fake", "fake", max_retries)
        self.config = config

    def complete(self, messages: Messages, schema: dict[str, Any]) -> str:
        # Only the request: the examples before it would add their keywords.
        text = messages[-1]["content"].split(REQUEST_MARK, 1)[-1]
        words = {w[:STEM] for w in re.findall(r"\w+", text.lower())}
        hits: dict[str, list[str]] = {}
        for d in self.config.departments:
            keywords = [*d.tags, *re.findall(r"\w+", f"{d.name_en} {d.name_ru}".lower())]
            matched = [k for k in keywords if k.lower()[:STEM] in words and len(k) > 2]
            if matched and not d.fallback:
                hits[d.id] = matched
        ranked = sorted(hits, key=lambda d: -len(hits[d]))[: len(self.config.routing.rank_match)]
        first_sentence = re.split(r"(?<=[.!?])\s|\n", text.strip(), maxsplit=1)[0]
        cyrillic = re.search(r"[а-яё]", text.lower()) and "ru" in self.config.languages
        ticket = {
            "who": None,
            "where": None,
            "systems": find_systems(text, self.config.systems),
            "when": None,
            "what": first_sentence[:200],
            "identifiers": [],
            "summary": " ".join(text.split()[:10]),
            "tags": [t for d in ranked for t in hits[d]][:6] or ["request"],
            "candidates": ranked or [self.config.fallback.id],
            "language": "ru" if cyrillic else self.config.languages[0],
        }
        return json.dumps(ticket, ensure_ascii=False)


def build_extractor(config: DepartmentsConfig, settings: Settings) -> Extractor:
    match settings.llm_backend:
        case "ollama":
            return OllamaExtractor(config, settings)
        case "openai":
            return OpenAIExtractor(config, settings)
        case "fake":
            return FakeExtractor(config)
        case _:
            raise NotImplementedError(
                f"LLM backend {settings.llm_backend!r} is not implemented yet"
            )


def add_llm_arguments(parser: argparse.ArgumentParser) -> None:
    """--backend and --model: pick the model for one run without editing .env."""
    parser.add_argument(
        "--backend",
        choices=["ollama", "openai", "fake"],
        help="LLM backend (default: LLM_BACKEND); fake = keyword matching, no model",
    )
    parser.add_argument(
        "--model", help="model of the backend (default: OLLAMA_MODEL or OPENAI_MODEL)"
    )

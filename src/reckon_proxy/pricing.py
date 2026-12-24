"""What a model call costs, from the token counts the API reports.

The table is a dated snapshot of each provider's published first-party price list, standard tier.
Nothing is guessed: a model that isn't listed has no price, and the gateway says so.

Read 2026-12-23 from
  https://platform.claude.com/docs/en/about-claude/pricing
  https://developers.openai.com/api/docs/pricing (and /models/<id> for the retired models)
  https://ai.google.dev/gemini-api/docs/pricing
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

PRICES_AS_OF = "2026-12-23"
MILLION = Decimal(1_000_000)
WEB_SEARCH_USD = Decimal("0.01")  # per search, at both providers
PREVIEW_SEARCH_USD = Decimal("0.025")  # OpenAI's preview tool, on models that don't reason
FILE_SEARCH_USD = Decimal("0.0025")  # OpenAI, per call
CONTAINER_USD = Decimal("0.03")  # OpenAI, 20 minutes of the smallest container
IMAGE_INPUT, IMAGE_OUTPUT = Decimal(8), Decimal(30)  # gpt-image-2, per million image tokens
ANTHROPIC_FAST = Decimal(2)  # fast mode is exactly twice standard on every model that has it
ANTHROPIC_US = Decimal("1.1")  # inference_geo: us


@dataclass(frozen=True)
class Price:
    """USD per million tokens, with cache writes as a multiple of input."""

    input: Decimal
    output: Decimal
    cache_read: Decimal
    write_short: Decimal = Decimal(1)  # Anthropic 5 minutes, OpenAI 30 minutes
    write_long: Decimal = Decimal(1)  # Anthropic 1 hour, OpenAI 12 hours
    long_over: int | None = None  # a prompt longer than this moves the whole request to the long rates
    long_input: Decimal = Decimal(1)
    long_output: Decimal = Decimal(1)
    source: str = "bundled"


@dataclass(frozen=True)
class Usage:
    """Token counts that don't overlap: `input` is only what was neither read from nor written to a cache."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    write_short: int = 0
    write_long: int = 0
    web_searches: int = 0

    @property
    def prompt(self) -> int:
        return self.input + self.cache_read + self.write_short + self.write_long

    def __add__(self, other: Usage) -> Usage:
        return Usage(*(getattr(self, f) + getattr(other, f) for f in self.__dataclass_fields__))


def cost(price: Price, usage: Usage, multiplier: Decimal = Decimal(1)) -> Decimal:
    is_long = price.long_over is not None and usage.prompt > price.long_over
    in_rate, out_rate = (price.long_input, price.long_output) if is_long else (Decimal(1), Decimal(1))
    prompt = (
        price.input * (usage.input + usage.write_short * price.write_short + usage.write_long * price.write_long)
        + price.cache_read * usage.cache_read
    )
    tokens = (prompt * in_rate + price.output * usage.output * out_rate) * multiplier / MILLION
    return tokens + usage.web_searches * WEB_SEARCH_USD


def _anthropic(row: str) -> tuple[str, Price]:
    model, inp, out, read = row.split()
    return model, Price(Decimal(inp), Decimal(out), Decimal(read), Decimal("1.25"), Decimal(2))


def _openai(row: str) -> tuple[str, Price]:
    model, inp, out, read, *flags = row.split()
    price = Price(Decimal(inp), Decimal(out), Decimal(read))
    if "write" in flags:
        price = replace(price, write_short=Decimal("1.25"), write_long=Decimal("2.5"))
    if "long" in flags:
        price = replace(price, long_over=272_000, long_input=Decimal(2), long_output=Decimal("1.5"))
    return model, price


# model, input, output, cache read. Cache writes are 1.25x (5 minutes) and 2x (1 hour) input on every model.
_ANTHROPIC = """
claude-fable-5-2   8    40   0.20
claude-mythos-5-2  8    40   0.20
claude-fable-5-1   10   50   0.25
claude-mythos-5-1  10   50   0.25
claude-fable-5     10   50   1
claude-mythos-5    10   50   1
claude-opus-5-6    4    20   0.20
claude-opus-5-5    4    20   0.20
claude-opus-5      5    25   0.50
claude-opus-4-8    5    25   0.50
claude-opus-4-7    5    25   0.50
claude-opus-4-6    5    25   0.50
claude-opus-4-5    5    25   0.50
claude-opus-4-1    15   75   1.50
claude-opus-4      15   75   1.50
claude-sonnet-5-6  2    10   0.10
claude-sonnet-5-5  2    10   0.10
claude-sonnet-5    2    10   0.20
claude-sonnet-4-6  3    15   0.30
claude-sonnet-4-5  3    15   0.30
claude-sonnet-4    3    15   0.30
claude-haiku-5-5   0.10 0.50 0.01
claude-haiku-4-5   1    5    0.10
"""

# model, input, output, cached input. "write": cache writes cost 1.25x (30 minutes) or 2.5x (12 hours) input,
# otherwise nothing extra. "long": over 272k prompt tokens, 2x input and 1.5x output.
# The last six are shut down; these are the final prices on their model pages.
_OPENAI = """
gpt-6.3-astra  8     40   0.40  write long
gpt-6.2-astra  8     40   0.40  write long
gpt-6-astra    10    50   1     write long
gpt-6.2-sol    2     10   0.10  write long
gpt-6.1-sol    2     10   0.10  write long
gpt-6-sol      2     10   0.20  write long
gpt-6.1-terra  1     5    0.05  write long
gpt-6-luna     0.10  0.50 0.01  write long
gpt-5.6-sol    5     30   0.50  write long
gpt-5.6-terra  2     12   0.20  write long
gpt-5.6-luna   0.20  1.20 0.02  write long
gpt-5.5        5     30   0.50  long
gpt-5.5-pro    30    180  30    long
gpt-5.4        2.50  15   0.25  long
gpt-5.4-pro    30    180  30    long
gpt-5.4-mini   0.75  4.50 0.075
gpt-5.4-nano   0.20  1.25 0.02
gpt-5.2        1.75  14   0.175
gpt-5.2-pro    21    168  21
gpt-5.1        1.25  10   0.125
gpt-4.1        2     8    0.50
gpt-4.1-mini   0.40  1.60 0.10
gpt-4o         2.50  10   1.25
gpt-4o-mini    0.15  0.60 0.075
gpt-5          1.25  10   0.125
gpt-5-mini     0.25  2    0.025
gpt-5-nano     0.05  0.40 0.005
o3             2     8    0.50
o4-mini        1.10  4.40 0.275
gpt-4.1-nano   0.10  0.40 0.025
"""

# OpenAI fast mode (reported as "priority"), as a multiple of standard. Models not listed here are assumed to be 2x.
_OPENAI_FAST = {
    "gpt-5-5": Decimal("2.5"),
    "gpt-4-1": Decimal("1.75"),
    "gpt-4-1-mini": Decimal("1.75"),
    "gpt-4o": Decimal("1.7"),
    "gpt-4o-mini": Decimal(5) / Decimal(3),
}

# model, input, output, cached input. Google's price list doesn't charge for writing to its implicit cache.
_GOOGLE = """
gemini-4-carbon                     4    20   0.20
gemini-4-neon                       3    15   0.15
gemini-helium                       1.50 7.50 0.075
gemini-4-hydrogen                   1.50 7.50 0.075
gemini-3.8-flash                    0.75 3.75 0.075
gemini-3.6-flash                    0.75 3.75 0.075
gemini-3.5-flash-lite               0.30 2.50 0.03
gemini-3.1-flash-lite               0.25 1.50 0.025
gemini-3.1-pro-preview              2    12   0.20
gemini-3.1-pro-preview-customtools  2    12   0.20
gemini-3-flash-preview              0.50 3    0.05
gemini-2.5-flash-lite               0.10 0.40 0.01
"""
_GOOGLE_LONG = ("gemini-3-1-pro-preview", "gemini-3-1-pro-preview-customtools")  # over 200k: 2x input, 1.5x output
# These two are at half price until the end of 2026.
_GOOGLE_PROMOTION = ("gemini-3-8-flash", "gemini-3-6-flash")
_PROMOTION_ENDS = date(2027, 1, 1)
_GOOGLE_AUDIO = {  # what audio input costs, as a multiple of text. The other models charge the same for both.
    "gemini-3-1-flash-lite": 2,
    "gemini-3-flash-preview": 2,
    "gemini-2-5-flash-lite": 3,
}
_GOOGLE_TIERS = {"flex": Decimal("0.5"), "priority": Decimal("1.8")}
_GOOGLE_FLEX_CACHE = {  # flex is half price, except for cached input on these
    "gemini-3-5-flash-lite": Decimal("0.02"),
    "gemini-3-1-pro-preview": Decimal("0.20"),
    "gemini-3-1-pro-preview-customtools": Decimal("0.20"),
    "gemini-3-flash-preview": Decimal("0.05"),
    "gemini-2-5-flash-lite": Decimal("0.01"),
}
GOOGLE_SEARCH_USD = Decimal("0.014")  # Google Search or Maps, per query, after 5,000 free ones a month
GOOGLE_OLD_SEARCH_USD = Decimal("0.035")  # Gemini 2.5, per request that was grounded, after 1,500 free ones a day

_DATE = re.compile(r"-(?:\d{8}|\d{4}-\d\d-\d\d|latest)$")
_NOT_AN_ALIAS = {"gpt-4o-2024-05-13"}  # a snapshot with its own, higher price


def key(model: str) -> str:
    """One spelling per model: `gpt-4.1-2025-04-14` and `gpt-4-1` are the same, `gpt-5` and `gpt-5-pro` are not."""
    model = model.strip().lower()
    if model not in _NOT_AN_ALIAS:
        model = _DATE.sub("", model)
    return model.replace(".", "-")


def _bundled() -> dict[str, Price]:
    rows = [_anthropic(r) for r in _ANTHROPIC.strip().splitlines()]
    rows += [_openai(r) for r in _OPENAI.strip().splitlines()]
    for model, inp, out, read in map(str.split, _GOOGLE.strip().splitlines()):
        price = Price(Decimal(inp), Decimal(out), Decimal(read))
        if key(model) in _GOOGLE_LONG:
            price = replace(price, long_over=200_000, long_input=Decimal(2), long_output=Decimal("1.5"))
        rows.append((model, price))
    table = {key(model): price for model, price in rows}
    table["claude-haiku-5-5"] = replace(
        table["claude-haiku-5-5"], long_over=100_000, long_input=Decimal(5), long_output=Decimal(5)
    )
    return table


def _today() -> date:
    return datetime.now(UTC).date()


class PriceBook:
    def __init__(
        self,
        overrides: Mapping[str, tuple[Decimal, ...]] | None = None,
        records: Iterable[Any] = (),
        today: Callable[[], date] = _today,
    ) -> None:
        self._today = today
        self._table = _bundled()
        self.live = self._merge(records)
        for model, (inp, out, *cached) in (overrides or {}).items():
            base = self._table.get(key(model))
            if base is None:  # full input price for cache reads: too high is the safe way for a budget to be wrong
                base = Price(inp, out, inp, Decimal("1.25"), Decimal("2.5"))
            read = cached[0] if cached else base.cache_read * inp / base.input if base.input else inp
            self._table[key(model)] = replace(base, input=inp, output=out, cache_read=read, source="override")

    def get(self, model: str) -> Price | None:
        name = key(model)
        price = self._table.get(name)
        if price and price.source == "bundled" and name in _GOOGLE_PROMOTION and self._today() >= _PROMOTION_ENDS:
            return replace(price, input=price.input * 2, output=price.output * 2, cache_read=price.cache_read * 2)
        return price

    def _merge(self, records: Iterable[Any]) -> int:
        """Take tokenprice's figures for models sold directly by their maker. Returns how many it used.

        Its feed holds every venue and tier, and can list one model at several prices (standard and fast, say).
        Where the direct listings disagree there is no telling which is standard, so the bundled price stays.
        """
        found: dict[str, set[tuple[Decimal, Decimal, Decimal | None]]] = {}
        for r in records:
            maker, _, model = r.model_raw.rpartition("/")
            if r.provider not in ("anthropic", "openai", "google") or maker not in ("", r.provider) or ":" in model:
                continue
            cached = None if r.cached_input_per_m is None else Decimal(str(r.cached_input_per_m))
            figures = (Decimal(str(r.input_per_m)), Decimal(str(r.output_per_m)), cached)
            found.setdefault(key(model), set()).add(figures)
        used = 0
        for model, figures in found.items():
            if len(figures) != 1:
                continue
            inp, out, cached = next(iter(figures))
            base = self._table.get(model)
            if base is None:
                write_long = Decimal(2) if model.startswith("claude") else Decimal("2.5")
                base = Price(inp, out, inp, Decimal("1.25"), write_long)
            read = cached if cached is not None else base.cache_read
            self._table[model] = replace(base, input=inp, output=out, cache_read=read, source="tokenprice")
            used += 1
        return used


def tokenprice_records() -> list[Any]:
    """The live tokenprice feed. Raises ImportError without the package, and OSError without the network."""
    import tokenprice

    tokenprice.refresh()
    return [r for model in tokenprice.models() for r in tokenprice.all_for(model)]


_MOST_TOKENS = 10**9  # far more than any request can use, so a larger count is garbage


def _int(value: Any) -> int:
    return value if isinstance(value, int) and 0 < value <= _MOST_TOKENS else 0


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _anthropic_usage(raw: dict[str, Any], assume_long: bool = False) -> Usage:
    written, split = _int(raw.get("cache_creation_input_tokens")), _dict(raw.get("cache_creation"))
    long = _int(split.get("ephemeral_1h_input_tokens")) if split else (written if assume_long else 0)
    return Usage(
        input=_int(raw.get("input_tokens")),
        output=_int(raw.get("output_tokens")),
        cache_read=_int(raw.get("cache_read_input_tokens")),
        write_short=max(0, written - long),
        write_long=long,
        web_searches=_int(_dict(raw.get("server_tool_use")).get("web_search_requests")),
    )


@dataclass(frozen=True)
class Charge:
    model: str
    usage: Usage
    usd: Decimal
    exact: bool = True


def anthropic_charges(book: PriceBook, model: str, raw: dict[str, Any]) -> list[Charge]:
    """One charge per model that ran.

    The top-level counts leave out compaction, advisor calls and attempts before a fallback. When there were any,
    `iterations` is the full record, and each entry is billed at the price of the model that ran it.
    """
    multiplier = ANTHROPIC_FAST if raw.get("speed") == "fast" else Decimal(1)
    if raw.get("inference_geo") == "us":
        multiplier *= ANTHROPIC_US
    total = _anthropic_usage(raw)
    entries = raw.get("iterations")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    if all(e.get("type") == "message" and e.get("model") in (None, model) for e in entries):
        parts = [(model, total)]
    else:
        # Entries can leave out the 5 minute / 1 hour split, so follow the top level when it only has 1 hour.
        long = total.write_long > 0
        parts = [(e.get("model") or model, _anthropic_usage(e, assume_long=long)) for e in entries]
        parts.append((model, Usage(web_searches=total.web_searches)))
    charges = []
    for name, usage in parts:
        if usage == Usage():
            continue
        price = book.get(name) or book.get(model)
        charges.append(
            Charge(name, usage, cost(price, usage, multiplier) if price else Decimal(0), book.get(name) is not None)
        )
    return charges


def openai_charges(book: PriceBook, model: str, raw: dict[str, Any], tier: Any = None) -> list[Charge]:
    """`prompt_tokens` includes cache reads and writes, and each token is billed at one rate only."""
    details = _dict(raw.get("prompt_tokens_details"))
    read, written = _int(details.get("cached_tokens")), _int(details.get("cache_write_tokens"))
    long = min(written, _int(_dict(details.get("cache_write_tokens_details")).get("ttl_12h_tokens")))
    usage = Usage(
        input=max(0, _int(raw.get("prompt_tokens")) - read - written),
        output=_int(raw.get("completion_tokens")),
        cache_read=read,
        write_short=written - long,
        write_long=long,
    )
    exact, multiplier = True, Decimal(1)
    if tier == "flex":
        multiplier = Decimal("0.5")
    elif tier in ("priority", "fast"):
        exact, multiplier = key(model) in _OPENAI_FAST, _OPENAI_FAST.get(key(model), Decimal(2))
    elif tier not in (None, "auto", "default", "standard", "scale"):
        exact, multiplier = False, Decimal(6)  # ultrafast, the dearest tier there is
    price = book.get(model)
    return [Charge(model, usage, cost(price, usage, multiplier) if price else Decimal(0), exact and price is not None)]


def responses_charges(
    book: PriceBook, model: str, raw: dict[str, Any], tier: Any, items: Iterable[Any], tools: Any
) -> list[Charge]:
    """The Responses API: the same token counts under other names, plus hosted tools with a price of their own.

    How long a container ran and which image model was used aren't reported, so those two are estimates.
    """
    counts = {
        "prompt_tokens": raw.get("input_tokens"),
        "completion_tokens": raw.get("output_tokens"),
        "prompt_tokens_details": raw.get("input_tokens_details"),
    }
    [charge] = openai_charges(book, model, counts, tier)
    items = [item for item in items if isinstance(item, dict)]
    kinds = [item.get("type") for item in items]
    hosted = _dict(raw.get("tool_usage"))
    if isinstance(hosted.get("web_search"), dict):
        searches = _int(hosted["web_search"].get("num_requests"))
    else:
        searches = sum(i.get("type") == "web_search_call" and _dict(i.get("action")).get("type") == "search"
                       for i in items)  # fmt: skip
    offered = [str(t.get("type")) for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []
    preview = any(t.startswith("web_search_preview") for t in offered) and key(model).startswith("gpt-4")
    usd = charge.usd + searches * (PREVIEW_SEARCH_USD if preview else WEB_SEARCH_USD)
    usd += kinds.count("file_search_call") * FILE_SEARCH_USD
    image = _dict(hosted.get("image_gen"))
    drawn = _int(image.get("input_tokens")) * IMAGE_INPUT + _int(image.get("output_tokens")) * IMAGE_OUTPUT
    # A shell result in the reply, rather than in the next request, means it ran in OpenAI's container.
    container = "code_interpreter_call" in kinds or "shell_call_output" in kinds
    usd += drawn / MILLION + (CONTAINER_USD if container else 0)
    exact = charge.exact and not (drawn or container or "image_generation_call" in kinds)
    return [Charge(model, replace(charge.usage, web_searches=searches), usd, exact)]


def _audio_tokens(details: Any) -> int:
    entries = details if isinstance(details, list) else []
    return sum(_int(d.get("tokenCount")) for d in entries if isinstance(d, dict) and d.get("modality") == "AUDIO")


def google_charges(book: PriceBook, model: str, raw: dict[str, Any], searches: int = 0) -> list[Charge]:
    """`promptTokenCount` includes what was cached. Thinking and tool results are counted apart, and billed too.

    Some searches a month are free, and which ones isn't reported, so a reply with any is charged in full and marked
    as an estimate. So is everything on a free key, which has no bill at all.
    """
    name, price = key(model), book.get(model)
    prompt = _int(raw.get("promptTokenCount"))
    read = min(prompt, _int(raw.get("cachedContentTokenCount")))
    usage = Usage(
        input=prompt - read + _int(raw.get("toolUsePromptTokenCount")),
        output=_int(raw.get("candidatesTokenCount")) + _int(raw.get("thoughtsTokenCount")),
        cache_read=read,
    )
    if price is None:
        return [Charge(model, usage, Decimal(0), exact=False)]
    tier = str(raw.get("serviceTier") or "standard").lower()
    known = tier in ("standard", "unspecified", "service_tier_unspecified", *_GOOGLE_TIERS)
    multiplier = _GOOGLE_TIERS.get(tier, Decimal(1)) if known else _GOOGLE_TIERS["priority"]  # the dearest there is
    if tier == "flex" and price.source == "bundled" and name in _GOOGLE_FLEX_CACHE:
        price = replace(price, cache_read=_GOOGLE_FLEX_CACHE[name] / multiplier)
    usd = cost(price, usage, multiplier)
    if (times := _GOOGLE_AUDIO.get(name, 1)) > 1:
        heard = min(read, _audio_tokens(raw.get("cacheTokensDetails")))
        fresh = min(prompt, _audio_tokens(raw.get("promptTokensDetails"))) - heard
        usd += (times - 1) * (price.input * max(0, fresh) + price.cache_read * heard) * multiplier / MILLION
    if searches:
        usd += GOOGLE_OLD_SEARCH_USD if name.startswith("gemini-2") else searches * GOOGLE_SEARCH_USD
    return [Charge(model, replace(usage, web_searches=searches), usd, exact=known and not searches)]

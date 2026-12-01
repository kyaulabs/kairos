"""One finite OKX Demo experiment. The model can veto a buy, never create an order."""

import json
import os

import aiohttp

from kairos.domain import SafetyError, dec

SECONDS = 7 * 86400
PHRASE = "AUTHORIZE OKX DEMO AI WEEK"
MODEL = "gpt-4.1-mini-2025-04-14"
OUTPUT = 16
# Standard text pricing in USD per million tokens. Reserve the *entire* model
# context before every request, not an estimate based on a local tokenizer.
CONTEXT = 1_047_576
INPUT_RATE, OUTPUT_RATE = dec("0.40"), dec("1.60")
RESERVE = (CONTEXT * INPUT_RATE + OUTPUT * OUTPUT_RATE) / 1_000_000


def terms():
    cap = dec(os.environ.get("KAIROS_DEMO_AI_BUDGET_USD") or 0)
    if (
        not os.environ.get("KAIROS_DEMO_OPENAI_KEY")
        or os.environ.get("KAIROS_DEMO_AI_MODEL") != MODEL
        or not RESERVE <= cap <= 100
    ):
        raise SafetyError(
            f"AI week disabled: privately configure the dedicated key, {MODEL}, and a per-run "
            f"USD inference cap of {RESERVE}–100 after checking current standard pricing"
        )
    return {
        "model": MODEL,
        "budget_usd": str(cap),
        "reserve_per_request_usd": str(RESERVE),
        "input_usd_per_million": str(INPUT_RATE),
        "output_usd_per_million": str(OUTPUT_RATE),
        "max_calls": 100,
        "goal_native_quote": "1000",
    }


def validate_start(e, pair, allocation):
    if (
        e.exchange != "okx-demo"
        or pair.quote not in {"USD", "USDT", "USDC"}
        or allocation != 100
        or e.ledger() is not None
        and (
            e.balance(pair.quote) != 100
            or any(dec(v) for a, v in e.ledger()["balances"].items() if a != pair.quote)
        )
    ):
        raise SafetyError(
            "AI week requires exactly 100 untouched demo quote units in cash; no resizing or adopting an existing portfolio"
        )


def ledger(e, scope):
    return e.store.get("ai-week:" + scope["id"], {"reserved_usd": "0", "calls": {}})


async def select(e, setup, plan):
    scope = e.permission()
    policy = scope["ai_week"]
    if e.exchange != "okx-demo" or scope["environment"] != "demo" or policy != terms():
        raise SafetyError("AI week consent no longer matches provider or environment")
    if not setup.closed_at <= e.clock() < setup.closed_at + 60:
        return False, "Confirmation expired before inference"
    candidate = setup.facts["candidate_id"]
    audit = ledger(e, scope)
    key = "ai-week:" + scope["id"]
    used = dec(audit["reserved_usd"])
    if (
        candidate in audit["calls"]
        or len(audit["calls"]) >= policy["max_calls"]
        or used + RESERVE > dec(policy["budget_usd"])
    ):
        return False, "Model allowance unavailable or confirmation already consumed"
    snapshot = {
        "instrument": scope["instrument"],
        "candidate": candidate,
        "confirmed_at": setup.closed_at,
        "family": setup.facts["selected_strategy"],
        "context": setup.facts.get("background_context"),
        **{
            k: plan[k]
            for k in (
                "entry_price",
                "target",
                "stop",
                "net_planned_R",
                "execution_scenario",
                "planning_fee_bps",
            )
        },
    }
    receipt = {
        "input": snapshot,
        "choice": "cash",
        "status": "unconfirmed",
        "requested_at": e.clock(),
    }
    audit["calls"][candidate] = receipt
    audit["reserved_usd"] = str(used + RESERVE)
    e.store.put(key, audit)  # Before I/O: a crash/timeout never restores unknown spend.
    body = {
        "model": MODEL,
        "max_completion_tokens": OUTPUT,
        "service_tier": "default",
        "store": False,
        "messages": [
            {
                "role": "system",
                "content": "Choose between this cost-qualified bullish Fibonacci demo entry and staying in cash. Use only supplied facts. If uncertain choose cash. Reply exactly enter or cash. You cannot size orders or change protection.",
            },
            {"role": "user", "content": json.dumps(snapshot, allow_nan=False)},
        ],
    }
    try:
        async with e.client.session.post(
            "https://api.openai.com/v1/chat/completions",
            json=body,
            headers={"Authorization": "Bearer " + os.environ["KAIROS_DEMO_OPENAI_KEY"]},
            timeout=aiohttp.ClientTimeout(total=8),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ValueError
            result = await response.json()
        (choice,) = result["choices"]
        usage = result["usage"]
        i, o = usage["prompt_tokens"], usage["completion_tokens"]
        action = choice["message"]["content"]
        if (
            type(i) is not int
            or not 0 < i <= CONTEXT
            or type(o) is not int
            or not 0 < o <= OUTPUT
            or result["model"] != MODEL
            or choice["finish_reason"] != "stop"
            or result.get("service_tier", "default") != "default"
            or choice["message"].get("tool_calls")
            or choice["message"].get("refusal")
            or action not in ("cash", "enter")
        ):
            raise ValueError
        cost = (i * INPUT_RATE + o * OUTPUT_RATE) / 1_000_000
        audit["reserved_usd"] = str(used + cost)
        receipt.update(
            choice=action,
            status="received",
            input_tokens=i,
            output_tokens=o,
            estimated_usd=str(cost),
        )
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
        receipt["status"] = "unverified; full reservation retained"
    receipt["finished_at"] = e.clock()
    e.store.put(key, audit)
    e.permission()  # Stop and elapsed authorization win even over a valid answer.
    current = setup.closed_at <= e.clock() < setup.closed_at + 60
    return receipt["choice"] == "enter" and current, "OpenAI: " + (
        receipt["choice"] if current else "expired"
    ) + "; " + receipt["status"]


def check_buy(e, scope, order):
    candidate = order["signal_facts"]["candidate_id"]
    receipt = ledger(e, scope)["calls"].get(candidate) or {}
    if (
        receipt.get("choice") != "enter"
        or receipt.get("status") != "received"
        or not (
            receipt["input"]["confirmed_at"] <= e.clock() < receipt["input"]["confirmed_at"] + 60
            and receipt["input"]["entry_price"] == order["price"]
        )
    ):
        raise SafetyError("Missing or expired model permission for this demo entry")

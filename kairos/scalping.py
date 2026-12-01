"""Paper-only rolling Bollinger mean reversion. No model calls or chart inputs."""

from kairos.domain import ZERO, SafetyError, dec


def key(engine):
    return f"scalp:{engine.mode}:{engine.settings['product']}:{engine.settings['pair']}"


def snapshot(engine):
    return engine.store.get(
        key(engine), {"position": None, "last_candle": None, "cooldown_until": 0}
    )


def quantity(engine, pair):
    if getattr(engine, "exchange", "") == "okx-demo":
        return engine.balance(pair.base) - dec(snapshot(engine).get("excluded_inventory", 0))
    return (
        engine.futures.position(pair)
        if engine.settings["product"] == "futures"
        else engine.balance(pair.base)
    )


def prepare(engine):
    if engine.mode not in {"dry-run", "paper"} or engine.settings["product"] not in {
        "spot",
        "futures",
    }:
        raise SafetyError("Bollinger scalping is paper-only for spot and linear Futures")
    pair = engine.resolve(engine.settings["pair"])
    state = snapshot(engine)
    position = state["position"]
    if engine.settings["product"] == "spot":
        others = {
            asset: dec(value)
            for asset, value in engine.ledger()["balances"].items()
            if asset not in {pair.base, pair.quote}
        }
    else:
        others = {
            market: dec(row["quantity"])
            for market, row in engine.futures.ledger()["positions"].items()
            if market != pair.id
        }
    if any(others.values()):
        raise SafetyError("Scalping requires one position only; use a flat paper portfolio")
    owned = sum(
        (
            (
                dec(order["filled"]) * (1 if order["side"] == "buy" else -1)
                + sum(
                    (
                        dec(x["fee_signed"])
                        for x in order.get("executions", [])
                        if x["fee_currency"] == order["base"]
                    ),
                    ZERO,
                )
            )
            for order in engine.orders(engine.mode)
            if position and order.get("scalp_id") == position["id"]
        ),
        dec((position or {}).get("inventory_adjustment", 0)),
    )
    if quantity(engine, pair) != owned:
        raise SafetyError(
            "Scalping cannot adopt unrelated holdings; close or reset the paper portfolio"
        )


def tag(engine, order):
    if order["strategy"] == "scalp":
        position = snapshot(engine)["position"]
        if not position:
            raise SafetyError("Scalping order has no durable protection plan")
        order["scalp_id"] = position["id"]


def valid_exit(engine, pair, side, volume):
    prepare(engine)
    held = quantity(engine, pair)
    return bool(
        snapshot(engine)["position"]
        and pair.id == engine.settings["pair"]
        and ZERO < volume <= abs(held)
        and side == ("sell" if held > 0 else "buy")
    )

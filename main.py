"""Momentum sniper for the $2 Sprint: 6-hour Solana memecoin paper-trading bot.

Strategy (from the dev-window data, see README.md):
  * Buy each coin ONCE, as early as the size cap allows (the first batch whose
    real-quote reserves let us buy >= 0.01 SOL). The launch pump is the only
    move that survives the 2-slot fill latency: after the first trade the price
    is as likely to fall as to rise, and every later entry tested worse.
  * Small, fixed stake (0.05 SOL) so one dead coin cannot hurt; at most the 5
    open positions the caps allow, so capital cycles through many coins.
  * Exit fast: take profit at +10%, stop out at -6%, and free the slot after
    100 slots (~40 s) if the coin never moved. Fees are ~2.9% a round trip, so
    the tight exits keep the bot near break-even on price and let the rare
    2-5x launch pay for the losers. A wide trailing stop would let winners run
    but on the dev window the drift-down on hundreds of duds swamps the tail.
  * One buy per mint, never a re-buy; sells are the full position, wide-open
    slippage (a rejected sell in a crash is worse than a bad fill).

All arithmetic is integer (prices are (vq, vt) reserve pairs, gains in bps), so
the two graded executions agree byte for byte. No randomness, no clock, no
network, no files: only the hello/batch/done stream on stdin/stdout.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (tuned on the kit's dev window) ---
STAKE_LAMPORTS = 50_000_000          # 0.05 SOL per coin
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: the round-trip floor
MIN_FIRST_TRADE_LAMPORTS = 0          # no filter on the first trade's size
MAX_FIRST_TRADE_LAMPORTS = 1_000_000_000  # skip coins whose first buy is >= 1 SOL
MAX_ENTRY_AGE_SLOTS = 0              # 0 = no age limit on deciding a coin
TAKE_PROFIT_BPS = 2500               # sell at +25% from the fill price
STOP_LOSS_BPS = 800                  # sell at -8% from the fill price
TRAIL_BPS = 2000                     # trailing stop: 20% below the peak
TRAIL_ARM_BPS = 1500                 # trailing stop arms once +15% up
MAX_HOLD_SLOTS = 300                 # free the slot after ~2 min flat
SCALE_GAIN_BPS = 0                   # 0 = no scale-in
SCALE_RQ_LAMPORTS = 0
SCALE_STAKE_LAMPORTS = 0
MAX_SLIPPAGE_BPS = 10_000            # wide open: never refuse a fill on price

# --- per-mint bookkeeping ---
# candidates: mint -> first-seen slot (created, not yet decided)
candidates = {}
# first_trade: mint -> quote lamports of its first TradeEvent
first_trade = {}
# latest price (vq, vt) seen on a mint, from its events or marks
latest = {}
# positions we hold: mint -> [entry_paid, entry_tokens, peak_vq, peak_vt,
#                             entry_slot, scaled]
held = {}
# mints whose buy is in flight (sent, fill not yet seen)
pending_buy = set()
# mints whose sell is in flight
pending_sell = set()
# mints with a scale-in buy in flight
pending_scale = set()
# mints already bought once (never re-buy)
decided = set()

STATS = {"buys": 0, "sells": 0, "fills": 0, "rejected": 0}


def _gain_bps(paid, tokens, vq, vt):
    """(current price / entry price - 1) in bps, integer math.

    Entry price is paid/tokens lamports per token; current price is vq/vt.
    """
    num = vq * tokens - vt * paid
    den = vt * paid
    return (num * 10_000) // den if den > 0 else 0


def _below_peak_by(vq, vt, pvq, pvt, trail_bps):
    """True when the current price is at least trail_bps below the peak price."""
    # vq/vt <= (pvq/pvt) * (10000 - trail) / 10000
    return vq * pvt * 10_000 <= pvq * vt * (10_000 - trail_bps)


def _above(vq, vt, pvq, pvt):
    """True when price (vq, vt) is above price (pvq, pvt)."""
    return vq * pvt > pvq * vt


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # --- fold in this batch's fills -------------------------------------
    for f in batch["fills"]:
        mint = f["mint"]
        cid = f["client_id"]
        if cid.startswith("_"):
            # harness close (complete / flatten / writeoff): position is gone
            held.pop(mint, None)
            continue
        if f["status"] == "filled" and f["side"] == "buy":
            pending_buy.discard(mint)
            pending_scale.discard(mint)
            paid = int(f["quote_lamports"])
            tokens = int(f["token_amount"])
            if tokens > 0 and paid > 0:
                rec = held.get(mint)
                if rec is None:
                    # first fill: entry price, peak = entry price
                    mark = latest.get(mint)
                    if mark is not None:
                        pvq, pvt = mark
                    else:
                        pvq, pvt = paid, tokens
                    held[mint] = [paid, tokens, pvq, pvt, int(f["slot"]), False]
                else:
                    # scale-in fill: blend the cost basis, keep the peak
                    rec[0] += paid
                    rec[1] += tokens
                    rec[5] = True
            STATS["fills"] += 1
        elif f["status"] == "filled" and f["side"] == "sell":
            held.pop(mint, None)
            pending_sell.discard(mint)
            STATS["sells"] += 1
        elif f["status"] in ("rejected", "failed"):
            if f["side"] == "buy":
                pending_buy.discard(mint)
                pending_scale.discard(mint)
            else:
                pending_sell.discard(mint)
            STATS["rejected"] += 1

    # positions the harness closed without a fill we saw (safety net)
    for mint in list(held):
        if mint not in state.positions:
            held.pop(mint, None)

    # --- latest prices: marks first (offset-shifted, what a sell fills
    # against), then this batch's events ----------------------------------
    marks = {}
    for mk in batch["marks"]:
        marks[mk["mint"]] = (int(mk["virtual_quote_reserves"]),
                             int(mk["virtual_token_reserves"]))
        latest[mk["mint"]] = marks[mk["mint"]]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            if mint not in candidates and mint not in decided:
                candidates[mint] = int(e["slot"])
        elif e["event"] == "TradeEvent":
            latest[mint] = (int(e["virtual_quote_reserves"]),
                            int(e["virtual_token_reserves"]))
            if mint not in first_trade:
                first_trade[mint] = int(e["quote_amount"])
        elif e["event"] == "CompleteEvent":
            candidates.pop(mint, None)

    # --- exits: check every held position -------------------------------
    for mint in sorted(state.positions):
        if mint in pending_sell:
            continue
        rec = held.get(mint)
        if rec is None:
            # position exists but we have no entry record (should not happen);
            # use the account's cost basis as the entry price.
            pos = state.positions[mint]
            rec = [pos.cost_lamports, pos.token_amount,
                   pos.cost_lamports, pos.token_amount, state.slot, False]
            held[mint] = rec
        paid, tokens, pvq, pvt, entry_slot, _scaled = rec
        cur = marks.get(mint) or latest.get(mint)
        if cur is None:
            continue
        vq, vt = cur
        if _above(vq, vt, pvq, pvt):
            rec[2], rec[3] = vq, vt
            pvq, pvt = vq, vt
        gain = _gain_bps(paid, tokens, vq, vt)
        exit_now = False
        if TAKE_PROFIT_BPS and gain >= TAKE_PROFIT_BPS:
            exit_now = True
        elif STOP_LOSS_BPS and gain <= -STOP_LOSS_BPS:
            exit_now = True
        elif (TRAIL_BPS and gain >= TRAIL_ARM_BPS
                and _below_peak_by(vq, vt, pvq, pvt, TRAIL_BPS)):
            exit_now = True
        elif MAX_HOLD_SLOTS and state.slot - entry_slot > MAX_HOLD_SLOTS:
            exit_now = True
        if exit_now:
            pos = state.positions[mint]
            if pos.token_amount > 0 and len(orders) < caps["max_orders_per_batch"]:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                pending_sell.add(mint)

    # --- scale-in: add to a winner that keeps proving itself ------------
    if SCALE_GAIN_BPS:
        for mint in sorted(state.positions):
            rec = held.get(mint)
            if rec is None or rec[5] or mint in pending_scale or mint in pending_sell:
                continue
            cur = marks.get(mint) or latest.get(mint)
            if cur is None:
                continue
            vq, vt = cur
            if _gain_bps(rec[0], rec[1], vq, vt) < SCALE_GAIN_BPS:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < SCALE_RQ_LAMPORTS:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(SCALE_STAKE_LAMPORTS, cap)
            if amount < MIN_BUY_LAMPORTS:
                continue
            free = state.free_cash_lamports()
            if free < amount + tx:
                continue
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            pending_scale.add(mint)

    # --- entries: decide each candidate seen in this batch ---------------
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in candidates:
            continue
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            candidates.pop(mint, None)
            continue
        if MAX_ENTRY_AGE_SLOTS and state.slot - candidates[mint] > MAX_ENTRY_AGE_SLOTS:
            candidates.pop(mint, None)
            continue
        if (MIN_FIRST_TRADE_LAMPORTS
                and first_trade.get(mint, 0) < MIN_FIRST_TRADE_LAMPORTS):
            # first trade too small to judge yet: keep waiting for a bigger one
            continue
        if (MAX_FIRST_TRADE_LAMPORTS
                and first_trade.get(mint, 0) > MAX_FIRST_TRADE_LAMPORTS):
            # first trade too big: the launch already spiked, fill would be dear
            candidates.pop(mint, None)
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        candidates.pop(mint, None)
        decided.add(mint)
        amount = min(STAKE_LAMPORTS, cap)
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        pending_buy.add(mint)
        free -= amount + tx
        slots -= 1
        STATS["buys"] += 1
    return orders


def on_done(state, done):
    cash = state.cash
    pnl = cash - int(state.hello["capital"]["lamports"])
    print(f"[bot] done: batches={state.seq} cash={cash} pnl_lamports={pnl} "
          f"buys={STATS['buys']} sells={STATS['sells']} "
          f"fills={STATS['fills']} rejected={STATS['rejected']} "
          f"distinct={len(decided)} open={len(state.positions)}",
          file=sys.stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)

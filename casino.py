"""Casino games: slots and blackjack. Pure game logic only; balances and the database live in app.py.

All randomness comes from the operating system (secrets.SystemRandom), so results can't be predicted, and all game
state stays on the server: the player never sees the deck or the dealer's hidden card until the hand is over.
"""

import secrets

_rng = secrets.SystemRandom()

# ---------------------------------------------------------------- slots
# Three independent reels. Each symbol's weight is how many of the reel's 21 stops show it.
SLOT_SYMBOLS = {  # key: (emoji, weight, pays for three in a row, as a multiple of the bet)
    "cherry": ("🍒", 6, 4),
    "lemon": ("🍋", 5, 8),
    "bell": ("🔔", 4, 15),
    "star": ("⭐", 3, 30),
    "diamond": ("💎", 2, 60),
    "seven": ("7️⃣", 1, 150),
}
SLOT_TWO_CHERRIES = 2   # any two cherries (not three)
SLOT_FIRST_CHERRY = 1   # a single cherry on the first reel gives the bet back
# With these numbers the machine pays back about 95.6% of what's bet over time and something wins on about 37% of
# spins (tests/test_casino.py works it out exactly).
_SLOT_KEYS = list(SLOT_SYMBOLS)
_SLOT_WEIGHTS = [SLOT_SYMBOLS[k][1] for k in _SLOT_KEYS]


def slot_multiplier(reels):
    """What a spin pays, as a multiple of the bet (0 for nothing)."""
    a, b, c = reels
    if a == b == c:
        return SLOT_SYMBOLS[a][2]
    cherries = list(reels).count("cherry")
    if cherries == 2:
        return SLOT_TWO_CHERRIES
    if a == "cherry":
        return SLOT_FIRST_CHERRY
    return 0


def spin_reels():
    return [_rng.choices(_SLOT_KEYS, weights=_SLOT_WEIGHTS)[0] for _ in range(3)]


def slot_emoji(key):
    return SLOT_SYMBOLS[key][0]


def reel_strip(final, length):
    """Symbols for a reel to scroll past before stopping on `final`, plus one after it that peeks in as the reel
    bounces to a stop (just for the animation; the result is already decided)."""
    filler = [slot_emoji(k) for k in _rng.choices(_SLOT_KEYS, weights=_SLOT_WEIGHTS, k=length)]
    return filler[:-1] + [slot_emoji(final)] + filler[-1:]


# ---------------------------------------------------------------- blackjack
# Six decks, reshuffled for every hand (so counting cards does nothing). Blackjack pays 3 to 2, the dealer stands on
# every 17 and checks for blackjack before you act, you can double on your first two cards, and there's no splitting
# or insurance.
BJ_DECKS = 6
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
SUITS = ["♠", "♥", "♦", "♣"]


def new_shoe():
    shoe = [r + s for _ in range(BJ_DECKS) for s in SUITS for r in RANKS]
    _rng.shuffle(shoe)
    return shoe


def card_rank(card):
    return card[:-1]


def hand_value(cards):
    """(best total, soft): soft means an ace is still being counted as 11."""
    total, aces = 0, 0
    for c in cards:
        r = card_rank(c)
        if r == "A":
            total, aces = total + 11, aces + 1
        elif r in ("J", "Q", "K"):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces:
        total, aces = total - 10, aces - 1
    return total, aces > 0


def is_blackjack(cards):
    return len(cards) == 2 and hand_value(cards)[0] == 21


def deal(shoe):
    """Start a hand: player gets cards 1 and 3, dealer 2 and 4 (the dealer's second card is face down)."""
    player = [shoe.pop()]
    dealer = [shoe.pop()]
    player.append(shoe.pop())
    dealer.append(shoe.pop())
    return {"shoe": shoe, "player": player, "dealer": dealer, "doubled": False}


def dealer_play(state):
    """Dealer draws to 17 or more (standing on soft 17 too)."""
    while hand_value(state["dealer"])[0] < 17:
        state["dealer"].append(state["shoe"].pop())


def settle(state):
    """Outcome of a finished hand and what it pays back, as a multiple of the total amount bet (bet, or 2x if doubled):
    ('blackjack', 2.5), ('win', 2), ('push', 1) or ('lose', 0)."""
    p, d = state["player"], state["dealer"]
    pv, dv = hand_value(p)[0], hand_value(d)[0]
    if is_blackjack(p) and not is_blackjack(d):
        return "blackjack", 2.5
    if is_blackjack(d) and not is_blackjack(p):
        return "lose", 0
    if is_blackjack(p) and is_blackjack(d):
        return "push", 1
    if pv > 21:
        return "lose", 0
    if dv > 21 or pv > dv:
        return "win", 2
    if pv == dv:
        return "push", 1
    return "lose", 0

"""Regression test for the panel-proven lowercase defect.

THE DEFECT (found by the review panel on the delta 6bb3e1e..e202edb and PROVEN by
executing the repo's own code):

    canonical_market_symbol("btc/usdt:usdt")  ->  "BTCUSDT:USDT"   (WRONG)
    canonical_market_symbol("BTC/USDT:USDT")  ->  "BTCUSDT"        (right)

The canonicaliser stripped the settle suffix with a CASE-SENSITIVE ":USDT" and only
upper-cased afterwards, so a lowercase ccxt spelling kept its ":usdt" and was
canonicalised into a market that exists nowhere else.

WHY THAT IS A REAL DEFECT AND NOT COSMETIC:

This module's contract is ONE canonical label per market. With the defect, the SAME
market gets TWO identities -- "BTCUSDT" from a pinned ``config_data["symbol"]`` and
"BTCUSDT:USDT" from the ccxt spelling -- which is precisely the duplicate-subscription
defect this module was written to remove. It also broke the /candle-health owner map
when commit 25964b9 removed the ".upper()" that ``_split_symbols`` used to apply before
calling in here: the owner map was keyed on one spelling while the registry lookup
asked for the other.

The fix upper-cases the symbol FIRST, which makes the settle-suffix strip
case-insensitive and changes nothing for an uppercase spelling.
"""

from bot_module.symbol_identity import canonical_market_symbol


class TestCanonicalMarketSymbolIsCaseInsensitive:
    """One market, one label - whatever case the spelling arrived in."""

    def test_lowercase_ccxt_spelling_collapses_to_the_legacy_label(self):
        # The exact defect: the ":usdt" suffix used to survive the strip.
        assert canonical_market_symbol("btc/usdt:usdt") == "BTCUSDT"
        assert canonical_market_symbol("eth/usdt:usdt") == "ETHUSDT"

    def test_every_case_variant_of_one_market_gives_one_label(self):
        spellings = [
            "BTCUSDT",
            "BTC-USDT",
            "BTC/USDT",
            "BTC/USDT:USDT",
            "BTC-USDT-SWAP",
            "btcusdt",
            "btc-usdt",
            "btc/usdt",
            "btc/usdt:usdt",
            "btc-usdt-swap",
            "Btc/Usdt:Usdt",
            "bTc-UsdT",
        ]
        labels = {canonical_market_symbol(s) for s in spellings}
        assert labels == {"BTCUSDT"}, (
            "one market must have exactly one canonical label, got %r for %r"
            % (labels, spellings)
        )

    def test_case_does_not_collapse_two_different_markets(self):
        # The guarantee must survive the fix: a BTCUSDT-pinned strategy still
        # refuses ETHUSDT, and a different quote stays a different market.
        assert canonical_market_symbol("eth/usdt:usdt") != canonical_market_symbol(
            "btc/usdt:usdt"
        )
        assert canonical_market_symbol("btc/usdc:usdc") != canonical_market_symbol(
            "btc/usdt:usdt"
        )

    def test_lowercase_quote_suffix_is_stripped(self):
        # The realistic ccxt spelling for a USDC-quoted market is "BTC/USDC:USDC"
        # (quote and settle both USDC) -> "BTCUSDC", in either case.
        assert canonical_market_symbol("btc/usdc:usdc") == "BTCUSDC"
        assert canonical_market_symbol("BTC/USDC:USDC") == "BTCUSDC"

    def test_lowercase_form_always_equals_its_uppercase_form(self):
        # The invariant that matters: the fix makes the canonicaliser
        # case-insensitive, so a lowercase spelling resolves to exactly the
        # same market as its uppercase form -- whatever the quote is.
        for upper, lower in [
            ("BTC/USDT:USDT", "btc/usdt:usdt"),
            ("BTC/USDT:USDC", "btc/usdt:usdc"),
            ("BTC/USDC:USDC", "btc/usdc:usdc"),
            ("BTC-USDT-SWAP", "btc-usdt-swap"),
            ("ETH/USDT:USDT", "eth/usdt:usdt"),
        ]:
            assert canonical_market_symbol(lower) == canonical_market_symbol(upper), (
                "%r and %r must be the same market" % (lower, upper)
            )

    def test_empty_and_none_stay_empty(self):
        assert canonical_market_symbol("") == ""
        assert canonical_market_symbol(None) == ""

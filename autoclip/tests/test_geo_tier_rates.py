"""Content Rewards campaigns that pay by country: tiers are kept, the campaign counts with a cautious expected rate."""
from __future__ import annotations

import pytest

from autoclip import compliance
from autoclip.types import Campaign

GEO = {"restOfWorld": [{"platform": "youtube", "rate": 0}, {"platform": "instagram", "rate": 0}],
       "tiers": [{"countries": ["CA", "US"], "label": "Tier 1", "platform": "youtube", "rate": 135},
                 {"countries": ["US", "CA"], "label": "Tier 1", "platform": "instagram", "rate": 135}]}


def enriched(geo, terms=None):
    c = Campaign(id="c", source="contentrewards", url="u", title="T", platforms=["instagram", "youtube"], brief_text="b", status="joined")
    pm = [{"platform": "youtube", "rate": 0}, {"platform": "instagram", "rate": 0}]
    return compliance.enrich_campaign_from_cr_api(c, {"data": {"id": "c", "configuration": {"payoutModel": pm, "geoRates": geo}}}, terms)


def test_a_campaign_that_pays_only_some_countries_is_payable_at_a_cautious_rate():
    c = enriched(GEO)
    assert c.score_factors["inputs"]["geo_tiers"]["youtube"] == {
        "rest": 0.0, "tiers": [{"countries": ["CA", "US"], "label": "Tier 1", "rate_usd": 1.35}]}
    assert c.platform_rates_usd["youtube"] == c.cpm_by_platform["youtube"] == pytest.approx(1.35 * compliance.GEO_TIER_VIEW_SHARE)
    assert compliance.platform_earns_in_country(c, "youtube")


def test_the_same_tiers_in_the_payout_terms_win_over_a_zero_flat_rate():
    c = enriched(None, {"data": [{"platform": "youtube", "rateCents": 0, "geoRates": GEO}]})
    assert c.platform_rates_usd["youtube"] == pytest.approx(0.405)


@pytest.mark.parametrize("rest, tiers, want", [(0, [0], 0.0), (100, [], 1.0), (100, [300], 1.6), (100, [300, 200], 1.3), (200, [100], 2.0)])
def test_the_expected_rate_uses_the_lowest_paying_tier(rest, tiers, want):
    geo = compliance.parse_geo_rates({"restOfWorld": [{"platform": "x", "rate": rest}],
                                      "tiers": [{"platform": "x", "rate": r, "countries": ["US"]} for r in tiers]})["x"]
    assert compliance.expected_geo_rate(None, geo) == pytest.approx(want)


def test_zero_everywhere_stays_unpayable():
    geo = {"restOfWorld": [{"platform": "youtube", "rate": 0}], "tiers": [{"platform": "youtube", "rate": 0, "countries": ["US"]}]}
    c = enriched(geo)
    assert c.platform_rates_usd["youtube"] == 0.0 and not compliance.platform_earns_in_country(c, "youtube")


@pytest.mark.parametrize("raw", [None, [], {}, "x", {"tiers": "x"}, {"tiers": [None, {"platform": "youtube"}]}, [{"rateCents": "bad", "country": "US"}]])
def test_missing_or_odd_country_rates_change_nothing(raw):
    assert compliance.parse_geo_rates(raw, "youtube") == {}

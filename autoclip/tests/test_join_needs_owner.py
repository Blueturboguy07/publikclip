"""Auto-join is for free campaigns without paperwork; anything else goes to the owner."""

import pytest

from autoclip.submit.contentrewards import join_needs_owner


@pytest.mark.parametrize("text", [
    "You must sign a contract before posting", "KYC is needed", "Please verify your identity to continue",
    "Entry fee: $10", "Pay $5 to join", "A refundable deposit applies", "Add a payout method to continue",
    "Upload your passport", "Connect your bank account",
])
def test_paperwork_or_money_is_for_the_owner(text):
    assert join_needs_owner(text)


@pytest.mark.parametrize("text", [
    "", "Join campaign", "Marvel Contest of Champions, paid per 1,000 views", "Pokemon drops at Best Buy",
    "Clip his talk about contracts and deposits", "Payout: $2 per 1k views, paid out weekly", "Subscribe to the channel",
])
def test_normal_campaign_text_is_not(text):
    assert join_needs_owner(text) is None

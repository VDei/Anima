"""Settings shared by the tests."""

# Everything that acts on its own is on by default. A test that counts wakes turns on only what it needs. Otherwise
# a briefing that happens to be due at this hour would wake the resident as well.
SILENT = {
    "morning_briefing_enabled": False,
    "life_checkin_enabled": False,
    "connectors_enabled": False,
    "email_channel_enabled": False,
    "email_triage_enabled": False,
    "federation_enabled": False,
}

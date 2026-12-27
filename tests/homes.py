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


def write_as_earlier_build(world):
    """Give the saved prompt of an open waking the guidance text that earlier builds wrote into it."""
    from anima.core.charter import FORMER_LIFE_PARTNER_GUIDANCE, life_partner_guidance
    with world.store.tx() as c:
        for row in c.execute("SELECT id, system_prompt FROM episodes WHERE status='running'").fetchall():
            now = life_partner_guidance(web_enabled=world.config.web_enabled, connectors_enabled=True)
            assert now in row["system_prompt"]
            c.execute("UPDATE episodes SET system_prompt=? WHERE id=?",
                      (row["system_prompt"].replace(now, FORMER_LIFE_PARTNER_GUIDANCE), row["id"]))

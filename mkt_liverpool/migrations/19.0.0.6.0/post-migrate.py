from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    # mkt_hub creates mkt.log.integration before this adapter is loaded, so
    # every Liverpool call is first stored as "other": classify them again.
    env = api.Environment(cr, SUPERUSER_ID, {})
    logs = env["mkt.log"].search([("channel_id.backend", "=", "liverpool")])
    env.add_to_compute(env["mkt.log"]._fields["integration"], logs)
    logs.flush_recordset(["integration"])

from odoo import api, fields, models


class MktLog(models.Model):
    """One row per API call. Marketplaces measure the seller by the share of
    calls without error, so this is also the source for that KPI."""

    _name = "mkt.log"
    _description = "Bitácora de llamadas a marketplace"
    _order = "id desc"

    channel_id = fields.Many2one("mkt.channel", ondelete="cascade", index=True)
    operation = fields.Char(string="Operación", index=True)
    method = fields.Char(string="Método")
    url = fields.Char(string="URL")
    status_code = fields.Integer(string="Código HTTP")
    ok = fields.Boolean(string="Correcta", index=True)
    duration_ms = fields.Integer(string="Duración (ms)")
    message = fields.Text(string="Detalle")

    @api.model
    def _record(self, channel, **vals):
        """Log in its own transaction: a failed call usually ends in a
        rollback, and those are exactly the calls the KPI must count."""
        vals = dict(vals, channel_id=channel.id)
        with self.env.registry.cursor() as cr:
            env = self.env(cr=cr, su=True)
            # A channel created in the current, uncommitted transaction is
            # not visible from the new cursor: log in the current one then.
            if env["mkt.channel"].browse(channel.id).exists():
                env["mkt.log"].create(vals)
                return
        self.sudo().create(vals)

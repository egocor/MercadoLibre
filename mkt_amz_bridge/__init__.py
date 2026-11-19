import logging

_logger = logging.getLogger(__name__)


def post_init_hook(env):
    """Apaga todas las tareas automáticas de los módulos connector_amazon*."""
    cron_ids = env["ir.model.data"].search([
        ("module", "=like", "connector_amazon%"),
        ("model", "=", "ir.cron"),
    ]).mapped("res_id")
    crons = env["ir.cron"].with_context(active_test=False).browse(cron_ids).exists()
    crons.write({"active": False})
    _logger.info("mkt_amz_bridge: %s tareas automáticas de Amazon apagadas", len(crons))

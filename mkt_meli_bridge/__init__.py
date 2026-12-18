from . import models
import logging

_logger = logging.getLogger(__name__)


def post_init_hook(env):
    """Apaga todas las tareas automáticas que trae meli_oerp."""
    cron_ids = env["ir.model.data"].search([
        ("module", "=", "meli_oerp"),
        ("model", "=", "ir.cron"),
    ]).mapped("res_id")
    crons = env["ir.cron"].with_context(active_test=False).browse(cron_ids).exists()
    crons.write({"active": False})
    _logger.info("mkt_meli_bridge: %s tareas automáticas de meli_oerp apagadas", len(crons))

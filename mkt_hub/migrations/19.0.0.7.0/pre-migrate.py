def migrate(cr, version):
    # The stored offers tab still shows offer_send_zero_qty, which no longer
    # exists: drop it so the base form validates; the XML loads it again.
    cr.execute(
        """
        DELETE FROM ir_ui_view
         WHERE id IN (SELECT res_id FROM ir_model_data
                       WHERE module = 'mkt_hub' AND name = 'view_mkt_channel_form_offers')
        """
    )
    cr.execute("DELETE FROM ir_model_data WHERE module = 'mkt_hub' AND name = 'view_mkt_channel_form_offers'")

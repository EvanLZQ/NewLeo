"""Oceanpayment embedded credit-card integration (terminal 21588702).

Modules: ``signatures`` (SHA-256 sign/verify + field normalisation), ``xml_parser`` (strict XML),
``client`` (order status query API), ``service`` (prepare / notice / back / status business
rules), ``views`` (HTTP). The whole integration is behind ``settings.OCEANPAYMENT_ENABLED``.
"""

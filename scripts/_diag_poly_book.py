"""Read-only diagnostic: Gamma up_price vs live BBO for the Polymarket 15m market."""
import time
from btc_edge.connectors.poly_client import PolymarketUSClient

client = PolymarketUSClient()
for i in range(3):
    res = client.resolve_15m_full()
    print(
        "ts=%.0f gamma_slug=%s up(Gamma)=%s down(Gamma)=%s | bbo bid=%s ask=%s mid=%s spread=%s | prob_up=%s"
        % (
            time.time(),
            res.get("gamma_slug"),
            res.get("up"),
            res.get("down"),
            res.get("bid"),
            res.get("ask"),
            res.get("mid"),
            res.get("spread"),
            res.get("prob_up"),
        )
    )
    time.sleep(3)

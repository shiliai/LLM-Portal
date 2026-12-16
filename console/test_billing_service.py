import json
import pytest
from billing import Billing, nanos


def test_billing_shared_balance_and_restart(tmp_path):
    service = Billing(tmp_path)
    account = dict(id="test", provider="openai")
    ledger = service.ledger
    assert ledger.summary("test")["available"] == 0
    body = json.dumps({"model": "demo", "input": "hi", "max_output_tokens": 5}).encode()
    def reserve():
        return service.reserve(account, "/v1/responses", body)
    service.prices.set_override("openai", "demo", dict(input="1", output="2", cache_read=".5"))
    with pytest.raises(ValueError):
        reserve()
    ledger.configure("test", nanos("1"), "none", "00:00", 1, "admin")
    ticket = reserve()
    service.prices.set_override("openai", "demo", dict(input="2", output="4", cache_read=".5"))
    ticket.finish("settled", {"input_tokens": 12, "output_tokens": 4}, "complete")
    assert ledger.summary("test")["spent"] == 20000
    pending = reserve()
    service.ledger.recover()
    assert ledger.summary("test")["frozen"] > 0
    ledger.resolve(pending.rid, 0, "admin", "not sent")
    assert ledger.summary("test")["available"] == nanos("0.99998")
    assert ledger.records()[0]["price"]["input"] == "1"


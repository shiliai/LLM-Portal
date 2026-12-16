import pytest

from billing_prices import Prices, actual_cost, reserve_cost


@pytest.fixture
def catalog():
    return {'openai': {'models': {'m': {'cost': {'input': 2, 'output': 4, 'cache_read': 0.5, 'tiers': [{'tier': {'type': 'context', 'size': 100}, 'input': 3, 'output': 6, 'cache_read': 1}]}, 'limit': {'context': 200, 'output': 50}}}}}


def test_sync_override_and_persistence(tmp_path, catalog):
    path = tmp_path / 'prices.db'
    db = Prices(path)
    db.sync(catalog)
    assert db.get('openai', 'm')['input'] == '2'
    assert db.get('openai', 'missing') is None
    db.set_override('openai', 'm', {'input': '0.25', 'output': '1', 'context': 1000, 'max_output': 10})
    db.sync(catalog)
    assert Prices(path).get('openai', 'm')['input'] == '0.25'
    db.set_override('openai', 'm', None)
    assert db.get('openai', 'm')['tiers'][0]['context'] == 100
    with pytest.raises(ValueError):
        db.sync({})
    assert db.get('openai', 'm')['input'] == '2'


def test_tier_cache_and_rounding(tmp_path, catalog):
    db = Prices(tmp_path / 'p.db')
    db.sync(catalog)
    p = db.get('openai', 'm')
    cost, counts = actual_cost(p, 'openai', {'prompt_tokens': 120, 'completion_tokens': 10, 'prompt_tokens_details': {'cached_tokens': 20}})
    assert counts == {'input': 100, 'output': 10, 'cache_read': 20, 'cache_write': 0}
    assert cost == 380000
    assert reserve_cost(p, 'openai', '/v1/chat/completions', {'model': 'm', 'messages': [], 'max_tokens': 10}) == 660000
    assert actual_cost({'input': '0.0001', 'output': '1', 'context': 10, 'max_output': 10}, 'openai', {'input_tokens': 1, 'output_tokens': 0})[0] == 1


def test_anthropic_cache_is_not_double_charged(tmp_path):
    db = Prices(tmp_path / 'p.db')
    db.set_override('anthropic', 'm', {'input': 3, 'output': 15, 'cache_read': '0.3', 'cache_write': '3.75', 'context': 100, 'max_output': 20})
    p = db.get('anthropic', 'm')
    amount, counts = actual_cost(p, 'anthropic', {'input_tokens': 10, 'output_tokens': 2, 'cache_read_input_tokens': 20, 'cache_creation_input_tokens': 5})
    assert amount == 84750
    assert counts == {'input': 10, 'output': 2, 'cache_read': 20, 'cache_write': 5}
    assert reserve_cost(p, 'anthropic', '/v1/messages', {'model': 'm', 'messages': [], 'max_tokens': 2}) == 405000


def test_unknown_costs_are_rejected(tmp_path):
    db = Prices(tmp_path / 'p.db')
    db.set_override('openai', 'm', {'input': 1, 'output': 2, 'cache_read': 0.5})
    p = db.get('openai', 'm')
    assert p['context'] == p['max_output'] == 128000
    with pytest.raises(ValueError):
        actual_cost({**p, 'cache_read': None}, 'openai', {'input_tokens': 2, 'output_tokens': 1, 'input_tokens_details': {'cached_tokens': 1}})
    with pytest.raises(ValueError):
        reserve_cost(p, 'openai', '/v1/responses', {'model': 'm', 'input': [{'type': 'input_image', 'image_url': 'x'}]})
    with pytest.raises(ValueError):
        reserve_cost(p, 'openai', '/v1/responses', {'model': 'm', 'input': 'x', 'tools': [{'type': 'web_search'}]})
    with pytest.raises(ValueError):
        reserve_cost(None, 'openai', '/v1/responses', {'model': 'm', 'input': 'x'})
    with pytest.raises(ValueError):
        actual_cost(p, 'anthropic', {'input_tokens': 1, 'output_tokens': 1, 'cache_creation': {'ephemeral_1h_input_tokens': 1}})

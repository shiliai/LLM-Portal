"""Persistent model prices and conservative text-only billing calculations."""
import json
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_CEILING

_KEYS = ('input', 'output', 'cache_read', 'cache_write')
_DEFAULT_CONTEXT = 128000


def _number(value):
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError('invalid price') from None
    if not n.is_finite() or n < 0 or n > 1000000 or n.as_tuple().exponent < -12:
        raise ValueError('invalid price')
    return str(n)


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError('invalid limit')
    return value


def _normalize(raw, manual=False):
    if not isinstance(raw, dict):
        raise ValueError('invalid price')
    cost = raw.get('cost', raw)
    limits = raw.get('limit', raw)
    if not isinstance(cost, dict) or not isinstance(limits, dict):
        raise ValueError('invalid price')
    result = {k: _number(cost[k]) if cost.get(k) is not None else None for k in _KEYS}
    if result['input'] is None or result['output'] is None:
        raise ValueError('missing price')
    result['context'] = _positive(limits.get('context', _DEFAULT_CONTEXT if manual else None))
    result['max_output'] = _positive(limits.get('max_output', result['context']) if manual else limits.get('output'))
    tiers = cost.get('tiers', [])
    if not isinstance(tiers, list):
        raise ValueError('invalid tiers')
    result['tiers'] = []
    for t in tiers:
        if not isinstance(t, dict):
            raise ValueError('unsupported tier')
        if manual and 'context' in t:
            threshold = t['context']
        elif isinstance(t.get('tier'), dict) and t['tier'].get('type') == 'context':
            threshold = t['tier'].get('size')
        else:
            raise ValueError('unsupported tier')
        item = {'context': _positive(threshold)}
        item.update({k: _number(t[k]) if t.get(k) is not None else result[k] for k in _KEYS})
        result['tiers'].append(item)
    # Some catalog entries expose only the legacy form.
    if not tiers and cost.get('context_over_200k') is not None:
        t = cost['context_over_200k']
        if not isinstance(t, dict):
            raise ValueError('invalid tier')
        item = {'context': 200000}
        item.update({k: _number(t[k]) if t.get(k) is not None else result[k] for k in _KEYS})
        result['tiers'].append(item)
    result['tiers'].sort(key=lambda t: t['context'])
    return result


class Prices:
    def __init__(self, path):
        self.path = str(path)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS prices (provider TEXT, model TEXT, price TEXT, PRIMARY KEY(provider, model))')
            db.execute('CREATE TABLE IF NOT EXISTS price_overrides (provider TEXT, model TEXT, price TEXT, PRIMARY KEY(provider, model))')

    def sync(self, catalog):
        if not isinstance(catalog, dict) or not catalog:
            raise ValueError('invalid catalog')
        rows = []
        for provider, entry in catalog.items():
            if not isinstance(provider, str) or not isinstance(entry, dict) or not isinstance(entry.get('models'), dict):
                raise ValueError('invalid catalog')
            for model, raw in entry['models'].items():
                try:
                    price = _normalize(raw)
                except ValueError:
                    continue
                rows.append((provider, model, json.dumps(price)))
        if not rows:
            raise ValueError('catalog contains no usable prices')
        with sqlite3.connect(self.path) as db:
            db.execute('DELETE FROM prices')
            db.executemany('INSERT INTO prices VALUES (?, ?, ?)', rows)

    def set_override(self, provider, model, price_or_None):
        if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model:
            raise ValueError('invalid provider or model')
        with sqlite3.connect(self.path) as db:
            if price_or_None is None:
                db.execute('DELETE FROM price_overrides WHERE provider=? AND model=?', (provider, model))
            else:
                price = _normalize(price_or_None, manual=True)
                db.execute('INSERT OR REPLACE INTO price_overrides VALUES (?, ?, ?)', (provider, model, json.dumps(price)))

    def get(self, provider, model):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT price FROM price_overrides WHERE provider=? AND model=?', (provider, model)).fetchone()
            if row is None:
                row = db.execute('SELECT price FROM prices WHERE provider=? AND model=?', (provider, model)).fetchone()
        return json.loads(row[0]) if row else None


def _snapshot(price):
    # Snapshots use a flattened tier representation; normalize them separately.
    if not isinstance(price, dict):
        raise ValueError('missing price')
    base = {k: _number(price[k]) if price.get(k) is not None else None for k in _KEYS}
    if base['input'] is None or base['output'] is None:
        raise ValueError('missing price')
    base['context'] = _positive(price.get('context'))
    base['max_output'] = _positive(price.get('max_output'))
    base['tiers'] = []
    for t in price.get('tiers', []):
        if not isinstance(t, dict):
            raise ValueError('invalid tier')
        item = {'context': _positive(t.get('context'))}
        item.update({k: _number(t[k]) if t.get(k) is not None else base[k] for k in _KEYS})
        base['tiers'].append(item)
    base['tiers'].sort(key=lambda t: t['context'])
    return base


def _tokens(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError('invalid token usage')
    return value


def _charge(counts, rates):
    total = Decimal(0)
    for k in _KEYS:
        if counts[k]:
            if rates.get(k) is None:
                raise ValueError('missing ' + k + ' price')
            total += Decimal(rates[k]) * counts[k] * 1000
    return int(total.to_integral_value(rounding=ROUND_CEILING))


def _text_only(value):
    if isinstance(value, list):
        return all(_text_only(v) for v in value)
    if isinstance(value, dict):
        if value.get('type') not in (None, 'text', 'input_text', 'output_text', 'message'):
            return False
        if 'cache_control' in value and value['cache_control'] != {'type': 'ephemeral'}:
            return False
        return all(_text_only(v) for k, v in value.items() if k != 'cache_control')
    return value is None or isinstance(value, (str, int, float, bool))


def reserve_cost(price, provider, path, payload):
    p = _snapshot(price)
    allowed = {
        ('openai', '/v1/chat/completions'): {'model','messages','max_tokens','max_completion_tokens','temperature','top_p','n','stream','stream_options','stop','seed','presence_penalty','frequency_penalty','logit_bias','user','response_format','reasoning_effort','store','metadata','tools','tool_choice','parallel_tool_calls','service_tier','safety_identifier','prompt_cache_key'},
        ('openai', '/v1/responses'): {'model','input','instructions','max_output_tokens','temperature','top_p','stream','store','metadata','reasoning','text','previous_response_id','truncation','tools','tool_choice','parallel_tool_calls','service_tier','safety_identifier','prompt_cache_key','include'},
        ('anthropic', '/v1/messages'): {'model','messages','system','max_tokens','temperature','top_p','top_k','stop_sequences','stream','metadata','thinking'},
    }
    keys = allowed.get((provider, path))
    if not keys or not isinstance(payload, dict) or set(payload) - keys or not payload.get('model'):
        raise ValueError('unsupported request')
    if provider == 'openai':
        tools = payload.get('tools', [])
        if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get('type') != 'function' for t in tools):
            raise ValueError('unsupported request')
        if payload.get('service_tier') not in (None, 'auto', 'default'):
            raise ValueError('unsupported request')
        include = payload.get('include')
        if include is not None and (not isinstance(include, list) or any(x != 'reasoning.encrypted_content' for x in include)):
            raise ValueError('unsupported request')
    if payload.get('previous_response_id') or not _text_only(payload.get('messages', payload.get('input'))) or not _text_only(payload.get('system', payload.get('instructions'))):
        raise ValueError('unsupported input')
    if provider == 'openai' and payload.get('n', 1) != 1:
        raise ValueError('multiple outputs unsupported')
    if provider == 'openai' and payload.get('response_format', {}).get('type') not in (None, 'text', 'json_object', 'json_schema'):
        raise ValueError('unsupported response format')
    requested = payload.get('max_completion_tokens', payload.get('max_tokens')) if path != '/v1/responses' else payload.get('max_output_tokens')
    output = p['max_output'] if requested is None else min(_positive(requested), p['max_output'])
    # Cache writes can cost more than ordinary input. Reserve the most expensive
    # applicable input rate across all tiers, regardless of likely cache hits.
    rates = [p] + p['tiers']
    uses_cache = 'cache_control' in json.dumps(payload)
    if provider == 'openai' and any(r['cache_read'] is None for r in rates):
        raise ValueError('missing cache read price')
    if provider == 'anthropic' and uses_cache and any(
        isinstance(block, dict) and isinstance(block.get('cache_control'), dict)
        and block['cache_control'].get('ttl') not in (None, '5m')
        for block in _blocks(payload)
    ):
        raise ValueError('unsupported cache duration')
    if provider == 'anthropic' and uses_cache and any(r['cache_write'] is None for r in rates):
        raise ValueError('missing cache write price')
    input_rate = max(Decimal(r[k]) for r in rates for k in ('input','cache_read','cache_write') if r[k] is not None)
    output_rate = max(Decimal(r['output']) for r in rates)
    return _charge({'input': p['context'], 'output': output, 'cache_read': 0, 'cache_write': 0}, {'input': str(input_rate), 'output': str(output_rate)})


def _blocks(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _blocks(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _blocks(value)


def _all_zero(value):
    if isinstance(value, dict):
        return all(_all_zero(v) for v in value.values())
    return type(value) is int and value == 0


def actual_cost(price, provider, usage):
    p = _snapshot(price)
    if not isinstance(usage, dict):
        raise ValueError('missing usage')
    if provider == 'openai':
        in_key = 'input_tokens' if 'input_tokens' in usage else 'prompt_tokens'
        out_key = 'output_tokens' if 'output_tokens' in usage else 'completion_tokens'
        if in_key not in usage or out_key not in usage:
            raise ValueError('missing usage')
        details = usage.get('input_tokens_details', usage.get('prompt_tokens_details', {})) or {}
        if not isinstance(details, dict) or any(not _all_zero(v) for k, v in details.items() if k != 'cached_tokens'):
            raise ValueError('unsupported input usage')
        output_details = usage.get('output_tokens_details', usage.get('completion_tokens_details', {})) or {}
        if not isinstance(output_details, dict) or any(v for k, v in output_details.items() if k not in ('reasoning_tokens', 'accepted_prediction_tokens', 'rejected_prediction_tokens')):
            raise ValueError('unsupported output usage')
        cached = _tokens(details.get('cached_tokens', 0))
        total_input = _tokens(usage[in_key])
        if cached > total_input:
            raise ValueError('invalid cache usage')
        counts = {'input': total_input-cached, 'output': _tokens(usage[out_key]), 'cache_read': cached, 'cache_write': 0}
    elif provider == 'anthropic':
        if 'input_tokens' not in usage or 'output_tokens' not in usage:
            raise ValueError('missing usage')
        if usage.get('server_tool_use') or usage.get('cache_creation', {}).get('ephemeral_1h_input_tokens', 0):
            raise ValueError('unsupported usage')
        counts = {'input': _tokens(usage['input_tokens']), 'output': _tokens(usage['output_tokens']), 'cache_read': _tokens(usage.get('cache_read_input_tokens', 0)), 'cache_write': _tokens(usage.get('cache_creation_input_tokens', 0))}
        total_input = counts['input'] + counts['cache_read'] + counts['cache_write']
    else:
        raise ValueError('unsupported provider')
    rates = p
    for tier in p['tiers']:
        if total_input > tier['context']:
            rates = tier
    return _charge(counts, rates), counts

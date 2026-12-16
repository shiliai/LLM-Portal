"""Cloud billing boundary: only the last hop owns a reservation."""
import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from decimal import Decimal

import httpx
from starlette.responses import JSONResponse

if __package__:
    from .billing_ledger import Ledger
    from .billing_prices import Prices, actual_cost, reserve_cost
else:
    from billing_ledger import Ledger
    from billing_prices import Prices, actual_cost, reserve_cost


def nanos(value):
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,9})?", str(value)):
        raise ValueError("金额格式错误")
    amount = int(Decimal(str(value)) * 10**9)
    if amount > 2**53 - 1:
        raise ValueError("amount too large")
    return amount


def unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate field")
    return obj


@dataclass
class Ticket:
    ledger: Ledger
    rid: str
    price: dict
    provider: str

    def finish(self, status, usage, reason):
        amount, tokens = 0, {}
        if status == "settled":
            try:
                amount, tokens = actual_cost(self.price, self.provider, usage)
            except Exception:
                status, reason = "frozen", "invalid_usage"
        self.ledger.finish(self.rid, status, amount, tokens, reason)


class Billing:
    def __init__(self, directory):
        self.ledger = Ledger(directory / "billing.db")
        self.prices = Prices(directory / "billing-prices.db")
        self.synced = 0
        self.sync_lock = asyncio.Lock()

    def reserve(self, account, path, body):
        payload = json.loads(body, object_pairs_hook=unique_object)
        if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
            raise ValueError("invalid model")
        provider, model = account["provider"], payload["model"]
        price = self.prices.get(provider, model)
        if not price:
            raise ValueError("model price unavailable")
        maximum = reserve_cost(price, provider, path, payload)
        if maximum <= 0:
            raise ValueError("unpriced request")
        rid = self.ledger.reserve(account["id"], provider, model, path, maximum, price)
        return Ticket(self.ledger, rid, price, provider)

    async def sync(self):
        async with self.sync_lock:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                response = await client.get("https://models.dev/api.json")
                response.raise_for_status()
                catalog = response.json()
            if not all(catalog.get(p, {}).get("models") for p in ("openai", "anthropic")):
                raise ValueError("模型目录无效")
            await asyncio.to_thread(self.prices.sync, {p: catalog[p] for p in ("openai", "anthropic")})
            self.synced = int(time.time())

    async def daily(self):
        while True:
            try:
                await self.sync()
            except Exception:
                logging.warning("Billing price refresh failed; retaining previous catalog")
                await asyncio.sleep(1800)
            else:
                await asyncio.sleep(86400)

    async def handle(self, request, console):
        session = await console.require(request)
        if isinstance(session, JSONResponse):
            return session
        op = request.path_params["op"]
        ledger = self.ledger
        accounts = {a["id"]: a for a in console._cloud_store.all()} if console._cloud_store else {}
        catalog = sorted({(a["provider"], m["upstream_model"]) for a in accounts.values() for m in a["models"]})
        if request.method == "GET":
            if op == "accounts":
                result = [{"id": k, "name": a["name"], "provider": a["provider"], **ledger.summary(k)}
                          for k, a in accounts.items()]
            elif op == "records":
                result = await asyncio.to_thread(ledger.records)
            elif op == "audit":
                result = ledger.audit()
            elif op == "prices":
                result = [{"provider": p, "model": m, "price": self.prices.get(p, m)} for p, m in catalog]
            else:
                return console.jerr("not found", 404)
            return JSONResponse({"data": result, "synced": self.synced}, headers={"Cache-Control": "no-store"})
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError()
            actor = session.get("alias") or "admin"
            ident = data.get("id")
            if op in ("configure", "reset") and ident not in accounts:
                return console.jerr("账号不存在", 404)
            if op == "configure":
                ledger.configure(ident, nanos(data["limit"]), data["cycle"], data["time"], data["day"], actor)
            elif op == "reset" and data.get("confirm") is True:
                ledger.reset(ident, actor)
            elif op == "resolve" and isinstance(data.get("reason"), str) and data["reason"].strip():
                ledger.resolve(ident, nanos(data["amount"]), actor, data["reason"].strip()[:250])
            elif op == "sync":
                await self.sync()
            elif op == "prices":
                provider, models = data["provider"], data["models"]
                if not isinstance(models, list) or not models or any((provider, m) not in catalog for m in models):
                    raise ValueError()
                for model in set(models):
                    self.prices.set_override(provider, model, data["price"])
            else:
                return console.jerr("请确认操作并填写核对原因", 400)
        except (ValueError, TypeError, KeyError, ArithmeticError, OverflowError):
            return console.jerr("设置无效或账单状态已变化，请刷新核对。", 400)
        except httpx.HTTPError:
            return console.jerr("目录同步失败，已保留原价。", 502)
        return JSONResponse({"ok": True})


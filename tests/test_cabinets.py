"""HTTP acceptance suite. In TM_TEST_POSTGRES mode the entire run rolls back."""
import hashlib
import hmac
import json
import os
import sqlite3
import time
import unittest
from contextlib import contextmanager
from decimal import Decimal
from urllib.parse import urlencode
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app import identity, providers, storage
from app.api import app


def launch(tg, token, **extra):
    fields = {"user":json.dumps({"id":tg}), "auth_date":str(int(time.time())),
              "query_id":uuid4().hex, **extra}
    secret = hmac.digest(b"WebAppData",token.encode(),"sha256")
    data = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    fields["hash"] = hmac.new(secret,data.encode(),"sha256").hexdigest()
    return urlencode(fields)


class Database:
    def __init__(self):
        self.pg = os.getenv("TM_TEST_POSTGRES") == "1"
        if self.pg:
            self.conn = storage.connect()
            self.conn.execute("BEGIN")
            return
        self.conn = sqlite3.connect(":memory:",check_same_thread=False)
        self.conn.create_function("now",0,lambda: __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).isoformat(" "))
        self.conn.executescript("""
          CREATE TABLE users(id INTEGER PRIMARY KEY, telegram_id INTEGER UNIQUE, last_active_at TEXT,is_blocked BOOLEAN DEFAULT FALSE);
          CREATE TABLE accounts(id INTEGER PRIMARY KEY,user_id INTEGER,mode TEXT,balance TEXT,equity TEXT,available TEXT,
            currency TEXT DEFAULT 'USDT',cycle INTEGER DEFAULT 1, UNIQUE(user_id,mode));
          CREATE TABLE ledger_entries(account_id INTEGER,type TEXT,amount TEXT,balance_after TEXT,ref TEXT);
          CREATE TABLE used_launches(digest TEXT PRIMARY KEY,expires_at TEXT);
          CREATE TABLE user_sessions(digest TEXT PRIMARY KEY,user_id INTEGER,expires_at TEXT,source_bot INTEGER);
          CREATE TABLE personal_bots(user_id INTEGER PRIMARY KEY,bot_id INTEGER UNIQUE,username TEXT,nonce BLOB,
            token_enc BLOB,verified_at TEXT DEFAULT CURRENT_TIMESTAMP);
          CREATE TABLE api_keys(id TEXT PRIMARY KEY,user_id INTEGER, env TEXT,key_hint TEXT,key_nonce BLOB,key_enc BLOB,
            secret_nonce BLOB,secret_enc BLOB,enc_key_version INTEGER,permissions TEXT,ip_restricted BOOLEAN,expires_at TEXT,
            last_verified_at TEXT,status TEXT DEFAULT 'active',UNIQUE(user_id,env));
          CREATE TABLE bot_instances(id INTEGER PRIMARY KEY,user_id INTEGER,mode TEXT,status TEXT DEFAULT 'stopped');
          CREATE TABLE exchange_entries(decision_id INTEGER PRIMARY KEY,bot_id INTEGER,state TEXT);
          CREATE TABLE trades(id INTEGER PRIMARY KEY,user_id INTEGER,account_id INTEGER,mode TEXT,side TEXT,symbol TEXT,
            status TEXT DEFAULT 'open',qty TEXT,leverage TEXT,avg_entry TEXT,initial_risk TEXT);
        """)

    def execute(self, sql, params=()):
        if self.pg:
            return self.conn.execute(sql,params)
        sql = sql.replace("%s","?").replace(" FOR UPDATE","")
        try:
            return self.conn.execute(sql, tuple(str(v) if isinstance(v,Decimal) or hasattr(v,"isoformat") else v for v in params))
        except sqlite3.IntegrityError as e:
            if "UNIQUE" in str(e):
                e.sqlstate = "23505"
            raise

    @contextmanager
    def transaction(self):
        self.execute("SAVEPOINT api_call")
        try:
            yield self
        except BaseException:
            self.execute("ROLLBACK TO SAVEPOINT api_call")
            raise
        finally:
            self.execute("RELEASE SAVEPOINT api_call")

    def close(self):
        self.conn.rollback()
        self.conn.close()


class CabinetHTTP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database()
        self.addCleanup(self.db.close)
        self.enterContext(patch("app.storage.connect",self.db.transaction))
        self.main_token = "120003:"+("X"*35)
        self.enterContext(patch.dict(os.environ, TELEGRAM_BOT_TOKEN=self.main_token,
                                    KEY_ENCRYPTION_SECRET="73"*32,DOMAIN="example.org"))
        self.bot_id = 2000000000 + uuid4().int % 1000000000
        self.bot_token = str(self.bot_id)+":"+("Y"*35)
        self.a = int(uuid4().int % (2**49))+2**50
        self.b = self.a+1
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.org/api/v1/")
        self.addAsyncCleanup(self.client.aclose)

    async def authenticate(self, tid, token=None, bot=None):
        raw = launch(tid,token or self.main_token)
        response = await self.client.post("auth/telegram",json=dict(init_data=raw,bot_id=bot))
        self.assertEqual(response.status_code,200,response.text)
        return {"Authorization":"Bearer "+response.json()["access_token"]}

    async def test_accounts_sessions_and_known_trade_id(self):
        aa = await self.authenticate(self.a)
        bb = await self.authenticate(self.b)
        again = await self.authenticate(self.a)
        for headers in (aa,bb):
            res = await self.client.get("me",headers=headers)
            self.assertEqual(Decimal(res.json()["account"]["balance"]),10000)
        a = (await self.client.get("me",headers=aa)).json()["account"]
        b = (await self.client.get("me",headers=bb)).json()["account"]
        self.assertNotEqual(a["id"],b["id"])
        account_url = f"me/accounts/{a['id']}"
        self.assertEqual((await self.client.get(account_url,headers=aa)).status_code,200)
        self.assertEqual((await self.client.get(account_url,headers=bb)).status_code,404)
        self.assertEqual((await self.client.get("me",headers=again)).json()["account"],a)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ledger_entries WHERE account_id=%s",(a["id"],)).fetchone()[0],1)
        uid = self.db.execute("SELECT user_id FROM accounts WHERE id=%s",(a["id"],)).fetchone()[0]
        trade = self.db.execute("""INSERT INTO trades(user_id,account_id,mode,side,symbol,qty,leverage,avg_entry,initial_risk)
            VALUES(%s,%s,'paper','Buy','BTCUSDT',1,1,100,5) RETURNING id""",(uid,a["id"])).fetchone()[0]
        self.assertEqual((await self.client.get(f"me/trades/{trade}",headers=aa)).status_code,200)
        self.assertEqual((await self.client.get(f"me/trades/{trade}",headers=bb)).status_code,404)
        self.assertEqual((await self.client.get("me/trades",headers=bb)).json(),[])
        self.assertEqual((await self.client.post("auth/logout",headers=aa)).status_code,200)
        self.assertEqual((await self.client.get("me",headers=aa)).status_code,401)

    async def test_replay_expiry_and_forgery(self):
        raw = launch(self.a,self.main_token)
        for data, expected in [(raw,200),(raw,401),(launch(self.a,"wrong"),401),
            (launch(self.a,self.main_token,auth_date=str(int(time.time())-400)),401),(raw+"&user=1",401)]:
            self.assertEqual((await self.client.post("auth/telegram",json={"init_data":data})).status_code,expected)

    async def test_keys_isolation_replacement_and_rejection(self):
        aa,bb = await self.authenticate(self.a),await self.authenticate(self.b)
        body={"api_key":"firstkey1234","api_secret":"secret0123456"}
        with patch("app.providers.bybit",return_value=({},True,None)) as verify:
            for env in ("live","bybit_demo"):
                self.assertEqual((await self.client.put("me/bybit/"+env,json=body,headers=aa)).status_code,200)
            self.assertEqual((await self.client.post("me/bybit/live/verify",headers=aa)).status_code,200)
            verify.assert_called_with("live",body["api_key"],body["api_secret"])
            self.assertEqual((await self.client.post("me/bybit/live/verify",headers=bb)).status_code,404)
            await self.client.delete("me/bybit/live",headers=bb)
            self.assertEqual((await self.client.get("me",headers=bb)).json()["keys"],[])
            result=await self.client.get("me",headers=aa)
            self.assertEqual(len(result.json()["keys"]),2)
            for value in body.values():
                self.assertNotIn(value,result.text)
            uid=self.db.execute("SELECT id FROM users WHERE telegram_id=%s",(self.a,)).fetchone()[0]
            row=self.db.execute("SELECT key_enc,secret_enc FROM api_keys WHERE user_id=%s AND env='live'",(uid,)).fetchone()
            self.assertNotIn(body["api_secret"].encode(),bytes(row[1]))
            await self.client.put("me/bybit/live",json=body|{"api_key":"updated9999"},headers=aa)
        with patch("app.providers.bybit",side_effect=providers.Rejected("Denied")):
            self.assertEqual((await self.client.put("me/bybit/live",json=body,headers=aa)).status_code,422)
            self.assertEqual((await self.client.post("me/bybit/live/verify",headers=aa)).status_code,422)
        keys=(await self.client.get("me",headers=aa)).json()["keys"]
        self.assertEqual([(k["hint"],k["status"]) for k in keys if k["env"]=="live"],[("9999","invalid")])
        await self.client.delete("me/bybit/live",headers=aa)
        self.assertEqual(len((await self.client.get("me",headers=aa)).json()["keys"]),1)

    async def test_personal_bot_is_owner_bound(self):
        aa,bb = await self.authenticate(self.a),await self.authenticate(self.b)
        bid=self.bot_id
        with patch("app.providers.telegram",return_value={"id":bid,"username":"example_bot","is_bot":True}) as tg:
            self.assertEqual((await self.client.put("me/bot",json={"token":self.bot_token},headers=aa)).status_code,200)
            self.assertEqual((await self.client.put("me/bot",json={"token":self.bot_token},headers=bb)).status_code,409)
            self.assertIsNone((await self.client.get("me",headers=bb)).json()["bot"])
            self.assertEqual((await self.client.post("me/bot/test",headers=bb)).status_code,404)
            await self.client.post("me/bot/test",headers=aa)
            self.assertEqual(tg.call_args.args[2]["chat_id"],self.a)
            await self.client.post("me/bot/menu",headers=aa)
            self.assertEqual(tg.call_args.args[2]["menu_button"]["web_app"]["url"],f"https://example.org/?bot={bid}")
            personal=await self.authenticate(self.a,self.bot_token,bid)
            other=await self.client.post("auth/telegram",json={"init_data":launch(self.b,self.bot_token),"bot_id":bid})
            self.assertEqual(other.status_code,403)
            await self.client.delete("me/bot",headers=aa)
            self.assertEqual((await self.client.get("me",headers=personal)).status_code,401)
            self.assertEqual((await self.client.get("me",headers=aa)).status_code,200)


class Credentials(unittest.TestCase):
    def test_bybit_hosts_signature_and_policy(self):
        info=dict(permissions={"Wallet":[],"ContractTrade":["Order"]}, readOnly=0,
                  ips=["192.0.2.1"],expiredAt="1970-01-01T00:00:00Z",deadlineDay=-2)
        for env,host in [("live","api.bybit.com"),("bybit_demo","api-demo.bybit.com")]:
            with patch("app.providers.query",return_value={"retCode":0,"result":info}) as query:
                providers.bybit(env,"key","secret")
                req=query.call_args.args[0]
                self.assertEqual(req.host,host)
                hdr={k.lower():v for k,v in req.header_items()}
                sign=hmac.new(b"secret",(hdr["x-bapi-timestamp"]+"key5000").encode(),"sha256").hexdigest()
                self.assertEqual(hdr["x-bapi-sign"],sign)
        for delta in [{"readOnly":1},{"permissions":{"Wallet":["Withdraw"],"ContractTrade":["Order"]}},
                      {"permissions":{"Wallet":["AccountTransfer"],"ContractTrade":["Order"]}},
                      {"ips":[],"deadlineDay":5},{"permissions":{"Wallet":[]}}]:
            with self.assertRaises(HTTPException):
                providers.policy(info|delta)

    def test_cipher_binds_owner(self):
        from cryptography.exceptions import InvalidTag
        with patch.dict(os.environ,KEY_ENCRYPTION_SECRET="11"*32):
            nonce,cipher=identity.seal("secret","1:live:key")
            with self.assertRaises(InvalidTag):
                identity.unseal(nonce,cipher,"2:live:key")
            with self.assertRaises(InvalidTag):
                identity.unseal(nonce,cipher[:-1]+bytes([cipher[-1]^1]),"1:live:key")

"""Shared execution regressions: no external RPC, wallet or real money."""
import asyncio
import json
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from campaign_v3 import cleanCampaign, validateCampaign
from run_configured_campaign import selectorCommand, selectorReady
from live_executor import LiveExecutor, ExecutionStore
from test_cleanup import CleanEntryTests
from test_sacrificial_lamb import WALLET

class SharedConfigTests(unittest.TestCase):
    def test_buying_block_default_and_custom_range(self):
        cfg=cleanCampaign(WALLET,"buyingBlocks")
        self.assertEqual(cfg["selector"],dict(name="buyingBlocks",decisionSeconds=30,minBuyingBlocks=3,maxBuyingBlocks=10))
        cfg["selector"].update(decisionSeconds=45,minBuyingBlocks=5,maxBuyingBlocks=15)
        cfg=validateCampaign(cfg)
        cmd=selectorCommand(cfg,Path("/repo"),Path("/python"),Path("/env"),Path("/detector"),Path("/selector"))
        for key,value in (("decision-seconds",45),("min-buying-blocks",5),("max-buying-blocks",15)):
            self.assertIn("--"+key,cmd)
            self.assertEqual(cmd[cmd.index("--"+key)+1],str(value))
        self.assertNotIn("execution",cfg)

    def test_same_rug_bans_for_both_policies(self):
        for name in ("buyingBlocks","concentration"):
            for sacrifice in (True,False):
                owner=SimpleNamespace(store=SimpleNamespace(configuredCampaign=cleanCampaign(WALLET,name),
                    sacrifice=sacrifice,flexLamb=False),ponsOrigin=lambda t:False)
                item={"event":{"source":"uniswapV4"},"venue":{"source":"uniswapV4","fee":100,"spacing":1,"hooks":"0x"+"0"*40}}
                self.assertEqual(LiveExecutor.entryExclusion(owner,"0x"+"1"*36+"7777",item),"EXPERIMENT_BANNED_TOKEN_SUFFIX_7777")
                item["venue"].update(fee=10000,spacing=200)
                self.assertEqual(LiveExecutor.entryExclusion(owner,WALLET,item),"BANNED_V4_RUG_TEMPLATE_1PCT_200_ZERO_HOOK")

    def test_selector_ready_requires_correct_policy_and_current_worker(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/"selector.sqlite3"
            now=time.time()
            with sqlite3.connect(p) as db:
                db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
                db.executemany("INSERT INTO meta VALUES(?,?)",[("selectorName","buyingBlocks"),("selectorReady","1"),("selectorHeartbeat",str(now)),("selectorPid","123")])
            self.assertTrue(selectorReady(p,"buyingBlocks",startedAt=now-1,expectedPid=123))
            self.assertFalse(selectorReady(p,"concentration"))
            self.assertFalse(selectorReady(p,"buyingBlocks",expectedPid=124))
            self.assertFalse(selectorReady(p,"buyingBlocks",startedAt=now+1))

class SharedEntryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=CleanEntryTests.asyncSetUp
    asyncTearDown=CleanEntryTests.asyncTearDown
    clean=CleanEntryTests.clean

    async def test_buying_block_full_entry_uses_clean_lifecycle(self):
        c=self.clean()
        c.store.configuredCampaign=cleanCampaign(WALLET,"buyingBlocks")
        c.store.db.execute("UPDATE selections SET decisionAt=?",(time.time()-30,))
        await LiveExecutor.processEntry(c.owner,c.selection())
        self.assertEqual(c.status(),"PROBE_PENDING")
        data=__import__("test_sacrificial_lamb").receipt(quantity=73)
        tx=c.store.transactions(c.selectionId,"PROBE_BUY")[0]
        data.update(transactionHash=tx["txHash"],blockHash="0x"+"ab"*32)
        c.rpc.canonical=dict(data)
        c.store.db.execute("UPDATE transactions SET state='CONFIRMED',receipt=? WHERE kind='PROBE_BUY'",(json.dumps(data),))
        c.gate.settle(c.store.transactions(c.selectionId,"PROBE_BUY")[0])
        previous=c.rpc.call
        async def rpc(method,params):
            if method=="eth_getBlockByNumber":
                return {"number":hex(10),"timestamp":hex(int(time.time())-60),"hash":"0x"+"ab"*32}
            return await previous(method,params)
        c.rpc.call=rpc
        c.rpc.head=509
        await LiveExecutor.processEntry(c.owner,c.selection())
        self.assertEqual(c.status(),"PROBE_CONFIRMED")
        c.gate.headCached=None
        c.rpc.head=510
        await LiveExecutor.processEntry(c.owner,c.selection())
        self.assertEqual(c.status(),"BUY_PENDING")
        self.assertEqual(c.routes.quoteCalls,2)
        self.assertEqual(len(c.owner.tx.signed),2)

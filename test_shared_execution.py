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

class SharedJournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_concentration_entry_timing import JournalDeadlineTests
        self.fixture=JournalDeadlineTests()
        await self.fixture.asyncSetUp()
        self.fixture.store.configuredCampaign=cleanCampaign(WALLET,"buyingBlocks")

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    async def test_active_signed_intent_is_not_abandoned_by_receipt_poller(self):
        f=self.fixture
        await f.journal.create("i","s","BUY",f.tx,1)
        await f.journal.reconcile()
        row=f.store.db.execute("SELECT state FROM transactions WHERE intentId='i'").fetchone()
        self.assertEqual(row[0],"SIGNED")

    async def test_restart_abandons_only_proven_never_submitted_entry(self):
        from wallet_transactions import TransactionJournal
        f=self.fixture
        await f.journal.create("i","s","BUY",f.tx,1)
        restarted=TransactionJournal(f.store,f.journal.rpc,f.account,None)
        await restarted.reconcile()
        self.assertEqual(f.store.db.execute("SELECT state FROM transactions WHERE intentId='i'").fetchone()[0],"EXPIRED_UNSENT")

    async def test_receipt_poll_cannot_abandon_intent_sent_during_read(self):
        from unittest.mock import patch
        from wallet_transactions import TransactionJournal
        f=self.fixture
        await f.journal.create("i","s","BUY",f.tx,1)
        restarted=TransactionJournal(f.store,f.journal.rpc,f.account,None)
        before=f.journal.rpc.call
        async def rpc(method,params):
            if method=="eth_getTransactionReceipt":
                with patch("wallet_transactions.sendRaw",new=AsyncMock(return_value="0x"+"00"*32)):
                    await restarted.broadcast("i")
                return None
            return await before(method,params)
        restarted.rpc.call=rpc
        await restarted.reconcile()
        self.assertEqual(f.store.db.execute("SELECT state FROM transactions WHERE intentId='i'").fetchone()[0],"SENT")

class SharedSchedulerTests(unittest.TestCase):
    def test_ready_entries_bounded_and_waiting_probes_cannot_starve_sacrifices(self):
        with TemporaryDirectory() as tmp:
            store=ExecutionStore(Path(tmp)/"execution.sqlite3",configuredCampaign=cleanCampaign(WALLET,"buyingBlocks"))
            try:
                now=time.time()
                for i in range(15):
                    store.db.execute("INSERT INTO selections(selectionId,token,decisionAt,event,status) VALUES(?,?,?,?,?)",
                        (str(i),"0x"+format(i+1,"040x"),now+i,"{}","PROBE_CONFIRMED" if i<10 else "LAMB_QUEUED"))
                owner=object.__new__(LiveExecutor)
                owner.store=store
                owner.active=set()
                owner.lamb=None
                owner.entryDispatchCursor=None
                owner.processEntry=AsyncMock()
                calls=[]
                def spawn(key,coro):
                    calls.append(key)
                    owner.active.add(key)
                    coro.close()
                owner.spawn=spawn
                for _ in range(8):
                    owner.active.clear()
                    owner.scheduleCleanEntries()
                    self.assertLessEqual(len(owner.active),4)
                self.assertIn("ENTRY:14",calls)
                self.assertEqual(set(calls),{"ENTRY:"+str(i) for i in range(15)})
            finally:store.db.close()

class SharedMonitorTests(unittest.TestCase):
    def test_buying_block_snapshot_records_its_own_evidence(self):
        from detector import EventJournal,decodeLog
        from test_detector import logTemplate
        from five_second_selector import SelectorStore,eligibleVenues
        from monitor_snapshot import readSnapshot
        from monitor_view import decisionCard
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"campaign.json").write_text(json.dumps(cleanCampaign(WALLET,"buyingBlocks")))
            det=EventJournal(root/"detector.sqlite3")
            sel=SelectorStore(root/"selector.sqlite3")
            try:
                ev=decodeLog(logTemplate("uniswapV4"))
                det.append(ev)
                v=eligibleVenues(ev)[0]
                key=sel.create(ev,v,time.time())
                sel.db.execute("INSERT INTO meta VALUES('selectorName','buyingBlocks')")
                sel.decide(key,"PASS",dict(policyName="buyingBlocks",buyBlockCount=5,coverageComplete=True,
                    decisionSeconds=30,minBuyingBlocks=3,maxBuyingBlocks=10,reason="buyingBlocksWithinRange"))
                view=readSnapshot(root)
                row=view["opportunities"][0]
                self.assertEqual(row["buyBlockCount"],5)
                self.assertEqual(row["policyName"],"buyingBlocks")
                self.assertIn("BUYING BLOCKS",decisionCard(row,view["now"]).plain)
                self.assertNotIn("MAX TRANSACTION SHARE",decisionCard(row,view["now"]).plain)
                self.assertFalse(any("concentration progress errors" in x for x in view["warnings"]))
            finally:
                sel.db.close()
                det.close()

class PaidExitAttemptTests(unittest.TestCase):
    def test_only_paid_transactions_count_when_allowance_still_insufficient(self):
        from live_executor import paidAttemptLimitReached
        store=SimpleNamespace(configuredCampaign=cleanCampaign(WALLET,"buyingBlocks"))
        self.assertFalse(paidAttemptLimitReached(store,[dict(state="EXPIRED_UNSENT")]*3))
        self.assertTrue(paidAttemptLimitReached(store,[dict(state="CONFIRMED")]*3))
        self.assertTrue(paidAttemptLimitReached(store,[dict(state="REVERTED")]*3))

class SharedFundingTests(unittest.IsolatedAsyncioTestCase):
    async def test_low_native_balance_is_classified_before_swap_simulation(self):
        from test_concentration_entry_timing import JournalDeadlineTests
        f=JournalDeadlineTests()
        await f.asyncSetUp()
        try:
            f.store.configuredCampaign=cleanCampaign(WALLET,"buyingBlocks")
            methods=[]
            old=f.journal.rpc.call
            async def rpc(method,params):
                methods.append(method)
                if method=="eth_getBalance":return "0x0"
                if method=="eth_call":raise RuntimeError("RPC_REVERT_OR_REJECTED")
                return await old(method,params)
            f.journal.rpc.call=rpc
            with self.assertRaisesRegex(RuntimeError,"INSUFFICIENT_NATIVE_ETH_FOR_SWAP"):
                await f.journal.create("i","s","BUY",f.tx,1)
            self.assertNotIn("eth_call",methods)
            f.account.sign_transaction.assert_not_called()
        finally:
            await f.asyncTearDown()

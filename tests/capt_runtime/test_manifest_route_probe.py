"""Synthetic route-witness policy cases; no network or provider calls."""
import csv
import io
import json
import unittest

from capt_runtime.manifest_execution_contract import digest, ManifestDenied
from capt_runtime.manifest_route_probe import compile_probe_plan, probe_eligible


def sources():
    buf = io.StringIO(newline="")
    rows, prompts = [], []
    for seq in range(1,100):
        i = f"fixture-{seq}"
        g = 1000 if seq <= 3 else 90100 if seq == 4 else 7500
        text = f"synthetic prompt {seq}"
        prompts.append(json.dumps({"invocation_id":i,"prompt":text}))
        rows.append(dict(call_sequence=seq,invocation_id=i,phase="R0",model_key="FIX",
                         model_id="fixture/model",provider="Fixture",precision="fp8",
                         allow_fallbacks="false",dispatch_wave=min(seq,4),
                         start_condition="none" if seq==1 else "all_earlier_probes_passed",
                         calls_in_wave=1 if seq<=3 else 96,
                         call_role="probe" if seq<=3 else "burst-long" if seq==4 else "burst-normal",
                         max_input_tokens=2000,overhead_reserve=500,max_generated_tokens=g,
                         call_token_limit=g+2500,deadline_seconds=(g*2+24)//25,reissue_ids="",
                         prompt_sha256=digest(text.encode()).removeprefix("sha256:"),
                         route_hash="UNSET",dispatchable="NO"))
    writer=csv.DictWriter(buf,fieldnames=list(rows[0]),lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    settings={"shared":{"messages":"one user message holding the assembled prompt; no system message, tools or response_format",
        "max_tokens":"the call's max_generated_tokens (reasoning and visible output together)",
        "reasoning":{"effort":"high"},"stream":True,"seed":"not sent",
        "provider":{"allow_fallbacks":False,"require_parameters":True},"client_retries":0,"follow_redirects":False},
        "models":{"FIX":{"model":"fixture/model","provider_order":["fixture/fp8"],
            "max_price_usd_per_million":{"prompt":0.0549,"completion":0.2196},
            "temperature":1.0,"top_p":1.0}}}
    return buf.getvalue().encode(), ("\n".join(prompts)+"\n").encode(), json.dumps(settings).encode()


class TestRouteProbe(unittest.TestCase):
    def compile(self, raw=None, **over):
        c,p,s=sources() if raw is None else raw
        args=dict(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
                  expected_prompt_hash=digest(p),expected_settings_hash=digest(s),
                  model_key="FIX",provider_name="Fixture",expected_precision="fp8")
        args.update(over)
        return compile_probe_plan(**args)

    def admit(self, plan, i, hist, **over):
        args=dict(attempt_id=f"fixture-{i}",history=hist,now_epoch=1,expires_at_epoch=2,
                  stopped=False,max_open=96)
        args.update(over)
        return probe_eligible(plan,**args)

    def test_all_calls_and_concurrency(self):
        plan=self.compile()
        hist={}
        for i in range(1,100):
            c=self.admit(plan,i,hist)
            hist[c.invocation_id]="passed" if i<=3 else "started"
        self.assertEqual(sum(x=="started" for x in hist.values()),96)
        self.assertEqual(plan.token_ceiling,1053100)
        self.assertEqual(plan.cost_ceiling_units,2312607600)
        self.assertEqual(plan.calls["fixture-4"].execution_seconds,7208)
        req=json.loads(plan.calls["fixture-4"].request_bytes)
        self.assertEqual(req["max_tokens"],90100)
        self.assertEqual(req["messages"],[{"role":"user","content":"synthetic prompt 4"}])
        self.assertNotIn("seed",req)
        self.assertEqual(req["provider"]["only"], ["fixture/fp8"])

    def test_failed_probe_stops_whole_burst(self):
        plan=self.compile()
        for state in ("failed","indeterminate","started"):
            with self.subTest(state=state),self.assertRaisesRegex(ManifestDenied,"PROBE_GATE"):
                self.admit(plan,4,{"fixture-1":"passed","fixture-2":"passed","fixture-3":state})

    def test_order_and_no_retry(self):
        plan=self.compile()
        hist={f"fixture-{i}":"passed" for i in range(1,4)}
        with self.assertRaisesRegex(ManifestDenied,"PROBE_ORDER"):
            self.admit(plan,5,hist)
        with self.assertRaisesRegex(ManifestDenied,"PROBE_ATTEMPT"):
            self.admit(plan,1,hist)

    def test_byte_mutation_and_source_equivalence(self):
        c,p,s=sources()
        with self.assertRaisesRegex(ManifestDenied,"PROBE_SOURCE_HASH"):
            self.compile((c+b"\n",p,s),expected_call_hash=digest(c))
        c=c.replace(b",90100,92600,",b",90101,92601,",1)
        with self.assertRaisesRegex(ManifestDenied,"PROBE_SOURCE_EQUIVALENCE"):
            self.compile((c,p,s))

    def test_prompt_hash_and_route_settings(self):
        c,p,s=sources()
        with self.assertRaisesRegex(ManifestDenied,"PROBE_PROMPT_HASH"):
            self.compile((c,p.replace(b"synthetic prompt 1",b"modified prompt 1",1),s))
        settings=json.loads(s)
        settings["shared"]["client_retries"]=1
        with self.assertRaisesRegex(ManifestDenied,"PROBE_SHARED_SETTINGS"):
            self.compile((c,p,json.dumps(settings).encode()))

    def test_stop_expiry_concurrency(self):
        plan=self.compile()
        hist={f"fixture-{i}":"passed" for i in range(1,4)}
        hist["fixture-4"]="started"
        for args,code in [({"stopped":True},"STOPPED"),({"now_epoch":2},"EXPIRED"),({"max_open":1},"CONCURRENCY")]:
            with self.subTest(code=code),self.assertRaisesRegex(ManifestDenied,code):
                self.admit(plan,5,hist,**args)

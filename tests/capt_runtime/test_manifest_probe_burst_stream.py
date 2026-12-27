"""J2 burst prestart and peer timing, without a peer-side response barrier."""
import threading
import time

from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC, HUMAN
from test_manifest_probe_stream import Peer, frame, scratch_key


def test_j2_all_prestarted_before_any_wire_and_96_peers_open():
    store=EventStore(":memory:")
    peers=[]
    try:
        h=Harness(store); h.probes()
        for n in range(4,100):
            h.reserve(n)
        observed={}
        lock=threading.Lock()
        def chunks(n):
            # Peer iteration starts only after full body has arrived.
            start=time.monotonic()
            with lock:
                observed[n]=[start,None]
            identity={"id":f"burst-j2-{n}","model":h.plan.model,"provider":h.plan.endpoint}
            yield frame(identity)
            for _ in range(40):
                yield frame({"choices":[{"delta":{"content":"x"},"finish_reason":None}]})
                time.sleep(0.1)
            yield frame({"choices":[{"delta":{},"finish_reason":"stop"}]})
            yield frame({"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":40,
                         "total_tokens":110,"cost":0.00000001}})
            yield b"data: [DONE]\n\n"
            with lock:
                observed[n][1]=time.monotonic()
        for n in range(4,100):
            peers.append(Peer(chunks(n)))
        entries=[(f"fixture-{n}",h.body(n),peer.transport) for n,peer in zip(range(4,100),peers)]
        before=time.monotonic()
        receipts=h.runtime.execute_burst_streams(h.key,requests=entries,actor=EXEC,command_id="j2-wave")
        assert len(receipts)==96 and all(r["probePassed"] for r in receipts)
        assert all(p.received==[h.body(n)] for n,p in zip(range(4,100),peers))
        # Durable starts must all precede the first persisted wire batch.
        events=[e for e in store.read_stream(STREAM) if e["payload"].get("attemptId") in {x[0] for x in entries}]
        starts=[i for i,e in enumerate(events) if e["eventType"]=="OfflineProbeStarted"]
        writes=[i for i,e in enumerate(events) if e["eventType"]=="OfflineProbeWireChunk"]
        assert len(starts)==96 and max(starts)<min(writes)
        for peer in peers:
            peer.close()
        assert len(observed)==96 and all(end is not None for _,end in observed.values())
        last=max(start for start,_ in observed.values())
        first_end=min(end for _,end in observed.values())
        peak=max(sum(start<=t<end for start,end in observed.values()) for t in [x[0] for x in observed.values()])
        print("J2: last full request received",round(last-before,3),"s; first peer completed",round(first_end-before,3),
              "s; naturally overlapping pipe peers",peak,"/96")
        assert peak==96
        assert len(h.phase()["dispositions"])==99
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        for p in peers:
            p.close()
        store.close()


def test_j2_paused_during_prestart_no_bytes_sent(monkeypatch):
    store=EventStore(":memory:")
    peers=[]
    try:
        h=Harness(store);h.probes()
        for n in range(4,100):
            h.reserve(n);peers.append(Peer([]))
        start=h.runtime.start
        def stop_after_start(*args,**kwargs):
            result=start(*args,**kwargs)
            if args[1]=="fixture-4":
                h.runtime.pause(h.key,actor=HUMAN,command_id="stop-prestart")
            return result
        monkeypatch.setattr(h.runtime,"start",stop_after_start)
        from capt_runtime.manifest_execution_contract import ManifestDenied
        import pytest
        entries=[(f"fixture-{n}",h.body(n),p.transport) for n,p in zip(range(4,100),peers)]
        with pytest.raises(ManifestDenied,match="PROBE_STOPPED"):
            h.runtime.execute_burst_streams(h.key,requests=entries,actor=EXEC,command_id="j2-stopped")
        for peer in peers:
            peer.close()
        assert all(p.received==[] for p in peers)
        assert h.phase()["paused"]
    finally:
        for p in peers:
            p.close()
        store.close()


def test_j14_one_worker_storage_failure_preserves_other_results(monkeypatch):
    from test_manifest_probe_runtime import GOV
    from capt_runtime.manifest_execution_contract import Liability
    store=EventStore(":memory:")
    peers=[]
    try:
        h=Harness(store);h.probes()
        for n in range(4,100):
            h.reserve(n)
            def chunks(n=n):
                identity={"id":f"j14-{n}","model":h.plan.model,"provider":h.plan.endpoint}
                yield frame({**identity,"choices":[{"delta":{"content":"x"},"finish_reason":"stop"}]})
                yield frame({"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":1,
                             "total_tokens":71,"cost":0}})
                yield b"data: [DONE]\n\n"
            peers.append(Peer(chunks()))
        original=h.runtime._apply
        def fail_one(action,actor,command_id,event):
            if action=="offline_probe_wire_chunk" and event["attemptId"]=="fixture-4":
                raise OSError("synthetic storage failure")
            return original(action,actor,command_id,event)
        monkeypatch.setattr(h.runtime,"_apply",fail_one)
        entries=[(f"fixture-{n}",h.body(n),p.transport) for n,p in zip(range(4,100),peers)]
        results=h.runtime.execute_burst_streams(h.key,requests=entries,actor=EXEC,command_id="j14")
        assert len(results)==96 and results[0]["status"]=="worker_fault"
        assert results[0]["receipt"] is None and results[0]["errorType"]=="OSError"
        assert results[0]["pauseRecorded"] and h.phase()["paused"]
        assert h.phase()["attempts"]["fixture-4"]["state"]=="started"
        assert all(r.get("attemptId")==f"fixture-{n}" for n,r in zip(range(4,100),results))
        assert all(h.phase()["attempts"][f"fixture-{n}"]["receipt"] is not None for n in range(5,100))
        assert len(h.phase()["dispositions"])==98
        h.runtime.recover_abandoned(h.key,"fixture-4",actor=GOV,command_id="j14-recovery")
        assert h.phase()["attempts"]["fixture-4"]["state"]=="indeterminate"
        assert len(h.phase()["dispositions"])==99
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        for p in peers:p.close()
        store.close()

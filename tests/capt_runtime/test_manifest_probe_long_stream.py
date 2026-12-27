"""Long-call batching witnesses for J1: actual pipes, durable RuntimeService."""
import os
import time

from capt_runtime import offline_probe_sse as sse
from capt_runtime.manifest_probe_runtime import STREAM
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_probe_runtime import Harness, EXEC
from test_manifest_probe_stream import Peer, frame, scratch_key


def test_j1_90101_single_token_events_reach_real_ledger():
    store=EventStore(":memory:")
    try:
        h=Harness(store)
        h.probes()
        h.reserve(4)
        call=h.plan.calls["fixture-4"]
        assert call.generated_tokens==90100 and call.token_limit > 90100
        identity={"id":"long-j1","model":h.plan.model,"provider":h.plan.endpoint}
        token=frame({"choices":[{"delta":{"content":"x"},"finish_reason":None}]})
        # 90,101 individual single-token events, deliberately one more than the
        # approved generation limit: parser must receive all; route must fail.
        chunks=[frame(identity)]+[token]*90101
        chunks.extend([frame({"choices":[{"delta":{},"finish_reason":"length"}]}),
                       frame({"choices":[],"usage":{"prompt_tokens":2000,"completion_tokens":90101,
                         "total_tokens":92101,"cost":0.00000001}}),b"data: [DONE]\n\n"])
        peer=Peer(chunks)
        start=time.monotonic()
        try:
            receipt=h.runtime.execute_stream(h.key,"fixture-4",body=h.body(4),transport=peer.transport,
                                             actor=EXEC,command_id="long-j1")
            assert peer.received==[h.body(4)]
        finally:
            peer.close()
        state=h.phase()["attempts"]["fixture-4"]["wire"]
        assert state["terminal"]=="done" and state["contentBytes"]==90101
        assert receipt["ending"]=="valid" and not receipt["probePassed"]
        assert state["chunkLimit"] > 90101 and state["sequence"] < 16384
        exact=b"".join(sse.decode(e["payload"]["dataBase64"]) for e in store.read_stream(STREAM)
                       if e["eventType"]=="OfflineProbeWireChunk" and e["payload"]["attemptId"]=="fixture-4")
        assert exact==b"".join(chunks)
        assert full_replay(store).aggregates[STREAM]==h.state()
        print("J1:",state["contentBytes"],"single-token events,",state["sequence"],"durable batches;",
              state["bytes"],"bytes;",round(time.monotonic()-start,3),"seconds incl replay")
    finally:
        store.close()


def test_j1_valid_long_stream_at_limit():
    store=EventStore(":memory:")
    try:
        h=Harness(store);h.probes();h.reserve(4)
        identity={"id":"long-j1-valid","model":h.plan.model,"provider":h.plan.endpoint}
        token=frame({"choices":[{"delta":{"reasoning":"x"},"finish_reason":None}]})
        chunks=[frame(identity)]+[token]*90100
        chunks.extend([frame({"choices":[{"delta":{},"finish_reason":"length"}]}),
                       frame({"choices":[],"usage":{"prompt_tokens":2000,"completion_tokens":90100,
                         "total_tokens":92100,"cost":0.00000001,"completion_tokens_details":{"reasoning_tokens":90100}}}),
                       b"data: [DONE]\n\n"])
        peer=Peer(chunks)
        try:
            r=h.runtime.execute_stream(h.key,"fixture-4",body=h.body(4),transport=peer.transport,
                                       actor=EXEC,command_id="long-j1-valid")
            assert peer.received==[h.body(4)]
        finally:
            peer.close()
        state=h.phase()["attempts"]["fixture-4"]["wire"]
        assert state["terminal"]=="done" and state["reasoningBytes"]==90100
        assert r["ending"]=="valid" and r["probePassed"] and r["outputTokens"]==0
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()
